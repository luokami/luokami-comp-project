"""Offline task-level source counters and live snapshots."""
import unittest
from unittest.mock import patch

import tests
from server import pipeline
from server.source_progress import SourceProgress, detail_issue
from tests import test_listing_pipeline as fixtures
from tests.test_denied_pipeline import _result, _success


class SourceProgressTests(unittest.TestCase):
    def test_city_transition_preserves_totals_but_clears_activity(self):
        progress = SourceProgress()
        labels = {"crexi": "Crexi"}
        progress.begin_city("Highland", labels)
        progress.update("crexi", listing="读取中", add={"candidates": 4, "reading": 1})
        old = progress.snapshot()
        progress.detail_result("crexi", {"blocked": True, "http_status": 403})
        progress.update("crexi", add={"processed": 2, "approved": 1, "retry": 1})
        self.assertEqual(old["rows"]["crexi"]["reading"], 1)
        self.assertEqual(progress.snapshot()["rows"]["crexi"]["issue"], "详情页 HTTP 403")
        progress.begin_city("Hollister", labels)
        new = progress.snapshot()
        row = new["rows"]["crexi"]
        self.assertEqual(new["city"], "Hollister")
        self.assertGreater(new["last_pass"], 0)
        self.assertEqual((row["issue"], row["detail"], row["reading"]), ("", "", 0))
        self.assertEqual((row["candidates"], row["processed"], row["approved"], row["retry"]),
                         (4, 2, 1, 1))

    def test_detail_failure_only_displays_verified_reason(self):
        self.assertEqual(detail_issue({"message": "net::ERR_CONNECTION_RESET https://secret"}),
                         "详情页连接失败（ERR_CONNECTION_RESET）")
        self.assertEqual(detail_issue({"http_status": 200, "blocked": True}), "详情页访问受限或需要验证")
        self.assertEqual(detail_issue({"unverified_address": True, "retryable": True}),
                         "详情页正文或地址未就绪")

    def test_blocked_list_and_blocked_detail_are_separate(self):
        fixtures.ListingPipelineTests.setUp(self)
        runner = pipeline.TaskRunner("offline", dict(
            city="Birmingham", state="AL", source="loopnet,crexi", workers=2, target=3))
        snapshots = []

        def detail(url):
            snapshots.append(runner.source_progress.snapshot())
            return {"blocked": True, "http_status": 403}

        page = _success("crexi", 456)
        page["total_pages"] = 1
        page["candidates"][0].update(spaces=[], price="")
        with patch.object(pipeline.loopnet, "search_candidates",
                          return_value=_result("fail", "HTTP 403", blocked=True)), \
                patch.object(pipeline.crexi, "search_candidates", return_value=page), \
                patch.object(pipeline.crexi, "fetch_broker_info", side_effect=detail):
            runner.run()
        self.assertEqual(len(snapshots), 1)
        active = snapshots[0]["rows"]["crexi"]
        self.assertEqual((active["reading"], active["busy"]), (1, 1))
        rows = runner.source_progress.snapshot()["rows"]
        self.assertEqual(rows["loopnet"]["listing"], "访问受限")
        self.assertEqual(rows["loopnet"]["issue"], "列表 HTTP 403")
        self.assertEqual(rows["loopnet"]["candidates"], 0)
        row = rows["crexi"]
        self.assertEqual((row["listing"], row["detail"]), ("已读完", "访问受限"))
        self.assertEqual((row["reading"], row["busy"]), (0, 0))
        self.assertEqual((row["candidates"], row["processed"], row["approved"], row["retry"]),
                         (1, 1, 0, 1))
