"""离线验证同一来源消化后再补货，未完成的页面不记为已检查。"""
import threading
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

import tests
from tests import test_source_recovery_pipeline as fixtures
from tests.test_parallel_dispatch import _page
from tests.test_source_outcomes import _key
from server import pipeline, store
from server.candidate_dispatch import admit_cards, page_batches


class PanelTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "需要 Node.js")
    def test_dispatch_and_raw_counts_with_legacy_fallback(self):
        html = (Path(__file__).resolve().parents[1] / "static/index.html").read_text(encoding="utf8")
        render = html[html.index("function renderSources("):html.index("function startTimers()",
                                                                      html.index("function renderSources("))]
        js = """
        const assert = require("node:assert/strict"), nodes = {};
        const $ = key => nodes[key] ??= {};
        const sourceBadge = String, esc = String;
        """ + render + """
        const row = {name:"CityFeet", listing:"已读取", candidates:220, processed:45, approved:5};
        for (const [dispatched, expected] of [[undefined,"—"],[0,"0"],[46,"46"]]) {
          renderSources({rows:[{...row, dispatched}]});
          const legacy = dispatched === undefined;
          assert.strictEqual($("#sourceDispatchNote").hidden, legacy);
          assert.ok($("#sourceRows").innerHTML.includes(legacy ? ">220</td>" : "<b>"+expected+"</b> / 220"));
          assert.ok($("#sourceRows").innerHTML.includes("11.1%"));
        }
        """
        subprocess.run(["node", "-e", js], check=True, timeout=8)


class BatchTests(unittest.TestCase):
    setUp = fixtures.SourceRecoveryPipelineTests.setUp
    runner = fixtures.SourceRecoveryPipelineTests.runner
    finish = fixtures.SourceRecoveryPipelineTests.finish

    def test_266_cards_keep_order_and_never_admit_more_than_six(self):
        cards = [dict(source="crexi", n=i) for i in range(266)]
        actual = []
        for page in page_batches("crexi", cards, lambda _: 0, lambda: False, size=6):
            batch = list(admit_cards({"crexi": page}, page, 6))
            self.assertLessEqual(len(batch), 6)
            actual.extend(batch)
        self.assertEqual(actual, cards)

    def test_single_source_refills_only_below_one_batch(self):
        runner = self.runner("crexi", 2)
        started, release = threading.Event(), threading.Event()
        pages, reads = [], []
        def search(*args, page, **kwargs):
            pages.append((page, len(reads)))
            return _page("crexi", *range(101, 106), last=False) if page == 1 else _page("crexi", 106)
        def fetch(url):
            started.set()
            release.wait(4)
            reads.append(url)
            return {"gone": True}
        with (patch.object(pipeline.crexi, "search_candidates", side_effect=search),
              patch.object(pipeline.crexi, "fetch_broker_info", side_effect=fetch)):
            worker = threading.Thread(target=runner.run, daemon=True)
            worker.start()
            try:
                self.assertTrue(started.wait(3))
                self.assertFalse(release.wait(.7))
                self.assertEqual(runner.dispatch_status()["dispatched"], 2)
                self.assertEqual(pages, [(1, 0)])
            finally:
                release.set()
                worker.join(8)
                if worker.is_alive():
                    runner.stopped = True
                    worker.join(2)
                    self.fail("queue stalled")
        # 两个工人时，第一页至少完成四条才能预读下一页；最后一条允许仍在处理中。
        self.assertEqual([p for p, _ in pages], [1, 2])
        self.assertIn(pages[1][1], (4, 5))
        self.assertEqual(len(set(reads)), 6)
        self.assertEqual(store.page_seen_set(_key("crexi")), {1, 2})
        self.assertEqual(runner.source_progress.snapshot()["rows"]["crexi"]["dispatched"], 6)

    def test_stop_during_batch_preserves_unfinished_page(self):
        runner = self.runner("crexi", 1)
        def stop(url):
            runner.stopped = True
            return {"gone": True}
        with (patch.object(pipeline.crexi, "search_candidates", return_value=_page("crexi", 201, 202)),
              patch.object(pipeline.crexi, "fetch_broker_info", side_effect=stop)):
            self.finish(runner)
        self.assertEqual(runner.dispatch_status()["dispatched"], 1)
        self.assertFalse(store.page_seen_set(_key("crexi")))

    def test_detail_denial_stops_remaining_batches_and_other_source_finishes(self):
        runner = self.runner("crexi,cbre", 2)
        runner._source_recovery = pipeline.SourceRecovery(delays=())
        with (patch.object(pipeline.crexi, "search_candidates", return_value=_page("crexi", *range(101,141))),
              patch.object(pipeline.crexi, "fetch_broker_info", return_value=fixtures._denied()) as denied,
              patch.object(pipeline.cbre, "search_candidates", return_value=_page("cbre", 501)),
              patch.object(pipeline.cbre, "fetch_broker_info", return_value={"gone": True}) as other):
            self.finish(runner)
        denied.assert_called_once()
        other.assert_called_once()
        row = runner.source_progress.snapshot()["rows"]["crexi"]
        self.assertEqual(row["candidates"], 40)
        self.assertLessEqual(row["dispatched"], 2)
        self.assertFalse(store.page_seen_set(_key("crexi")))
        self.assertEqual(store.page_seen_set(_key("cbre")), {1})

    def test_network_failure_leaves_retry_record_not_a_traceback(self):
        runner = self.runner("crexi", 1)
        with (patch.object(pipeline.crexi, "search_candidates", return_value=_page("crexi", 301)),
              patch.object(pipeline.crexi, "fetch_broker_info",
                           side_effect=pipeline.NetworkRecoveryFailed("ERR_CONNECTION_RESET secret"))):
            logs = self.finish(runner)
        self.assertIn("网络连接失败", logs)
        self.assertNotIn("secret", logs)
        row, = store.list_records()
        self.assertEqual(row["conclusion"], "待重试")
        self.assertIn("网络连接失败", row["notes"])
        self.assertFalse(store.page_seen_set(_key("crexi")))
