"""Exercise the real listing queue with isolated SQLite and bounded, offline events."""
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from contextlib import contextmanager

import tests
from tests import test_listing_pipeline as fixtures
from tests.test_backup_pipeline import _OfflineQueue
from tests.test_denied_pipeline import _result, _success
from server import config, pipeline, store
from server.steps import cbre, commercialcafe, commercialsearch, crexi


def _page(source, *numbers, last=True):
    cards = [_success(source, n)["candidates"][0] for n in numbers]
    for card in cards:
        card.update(price="", phone="", spaces=[])
    return _result("pass", "offline", page_ok=True, total_pages=1 if last else 2,
                   last_page=last, candidates=cards)


class ParallelDispatchTests(unittest.TestCase):
    def setUp(self):
        # Guard even the fixture's initial schema setup and background connections.
        temp = Path(tempfile.gettempdir()).resolve()
        live = (Path(__file__).resolve().parents[1] / "data/app.db").resolve()
        connect = store.sqlite3.connect

        def guarded_connect(database, *args, **kwargs):
            path = Path(database).resolve()
            self.assertNotEqual(path, live)
            self.assertEqual(path.parent.parent, temp)
            self.assertIn(path, {(config.DATA_DIR / name).resolve()
                                 for name in ("app.db", "source_sync.sqlite3")})
            return connect(database, *args, **kwargs)

        self.enterContext(patch.object(store.sqlite3, "connect", guarded_connect))
        fixtures.ListingPipelineTests.setUp(self)
        self.enterContext(patch.object(pipeline, "queue", SimpleNamespace(
            Queue=_OfflineQueue, Empty=queue.Empty, Full=queue.Full,
        )))
        from server.shared_pacing import SharedPacing
        real_reads = pipeline.SourceReads
        self.enterContext(patch.object(
            pipeline, "SourceReads",
            side_effect=lambda **kw: real_reads(
                SharedPacing(False), gaps={}, vendor_gaps={}, jitter=0.0, window_limits={},
            ),
        ))

    def runner(self, sources):
        return pipeline.TaskRunner("offline-parallel", {
            "city": "Birmingham", "state": "AL", "price_min": 500, "price_max": 2000,
            "source": sources, "workers": 6, "target": 30,
        })

    def check_finished(self, runner):
        messages = "\n".join(e.get("message", "") for e in runner.history)
        self.assertTrue(runner.done)
        self.assertNotRegex(messages, "Traceback|候选处理异常|读取异常|处理异常")
        pipeline.smarty.verify_address.assert_not_called()

    def test_six_workers_begin_before_slow_source_returns(self):
        runner = self.runner("cbre,crexi")
        slow_started = threading.Event()
        all_busy = threading.Event()
        lock = threading.Lock()
        active = set()
        checks = []
        snapshots = []

        def slow(*args, **kwargs):
            slow_started.set()
            checks.append(all_busy.wait(5))
            return _result("warn", "no matches", not_found=True)

        def fast(*args, **kwargs):
            checks.append(slow_started.wait(5))
            return _page("crexi", *range(101, 107))

        # 六名工人可同时核对名单，即使同一网站的网络读取必须排队。
        sanitize = pipeline.cross_lookup.sanitize_contact

        def check_card(card):
            thread = threading.current_thread()
            if not getattr(runner._wid_tls, "wid", None):
                return sanitize(card)
            with lock:
                if thread in active:
                    return sanitize(card)
                active.add(thread)
                if len(active) == 6:
                    snapshots.append(runner.dispatch_status())
                    all_busy.set()
            checks.append(all_busy.wait(5))
            return sanitize(card)

        with patch.object(cbre, "search_candidates", side_effect=slow), \
                patch.object(crexi, "search_candidates", side_effect=fast), \
                patch.object(pipeline.cross_lookup, "sanitize_contact", side_effect=check_card), \
                patch.object(crexi, "fetch_broker_info", return_value={"gone": True}) as fetch:
            runner.run()
        self.check_finished(runner)
        self.assertEqual(checks, [True] * 8, "A slow source stalled the six workers")
        self.assertEqual(fetch.call_count, 6)
        self.assertEqual(runner.processed, 6)
        self.assertEqual(len(store.list_records()), 6)
        self.assertCountEqual(snapshots[0]["busy"], range(1, 7))
        self.assertIn("CBRE", snapshots[0]["searching"])
        status = runner.dispatch_status()
        self.assertEqual(status["dispatched"], 6)
        self.assertEqual(status["queued"], 0)
        self.assertFalse(status["busy"] or status["searching"])

    def test_late_same_unit_price_conflict_stops_fast_detail_before_address_check(self):
        runner = self.runner("crexi,cbre")
        reading_detail = threading.Event()
        checks = []

        def late_card(*args, **kwargs):
            checks.append(reading_detail.wait(5))
            result = _page("cbre", 123)
            result["candidates"][0]["spaces"] = [fixtures.suite(101, 800, 1800)]
            return result

        def detail(url):
            reading_detail.set()
            return {"spaces": [fixtures.suite(101, 800, 1250)]}

        with patch.object(crexi, "search_candidates", return_value=_page("crexi", 123)), \
                patch.object(cbre, "search_candidates", side_effect=late_card), \
                patch.object(crexi, "fetch_broker_info", side_effect=detail), \
                patch.object(cbre, "fetch_broker_info") as second:
            runner.run()
        self.check_finished(runner)
        self.assertEqual(checks, [True])
        second.assert_not_called()
        row, = store.list_records()
        self.assertEqual(row["conclusion"], "不通过")
        self.assertIn("月租", row["notes"])
        self.assertEqual(row["quality"]["comparisons"][0]["monthly"], 1800)

    def test_duplicate_only_peer_page_releases_price_check_before_page_two_returns(self):
        runner = self.runner("crexi,cbre")
        reading_detail = threading.Event()
        checked = threading.Event()
        checks = []
        update = store.update_record

        def save(record_id, **fields):
            result = update(record_id, **fields)
            if fields.get("conclusion") == "不通过" and "月租" in fields.get("notes", ""):
                checked.set()
            return result

        def late(*args, page, **kwargs):
            if page == 1:
                # Deliberately return only a duplicate after Crexi began its detail.
                checks.append(reading_detail.wait(5))
                result = _page("cbre", 123, last=False)
                result["candidates"][0]["spaces"] = [fixtures.suite(101, 800, 1800)]
                return result
            checks.append(checked.wait(5))
            return _result("warn", "no more listings", empty=True)

        def detail(url):
            reading_detail.set()
            return {"spaces": [fixtures.suite(101, 800, 1250)]}

        with patch.object(crexi, "search_candidates", return_value=_page("crexi", 123)), \
                patch.object(cbre, "search_candidates", side_effect=late) as search, \
                patch.object(crexi, "fetch_broker_info", side_effect=detail), \
                patch.object(cbre, "fetch_broker_info") as duplicate, \
                patch.object(store, "update_record", save):
            runner.run()
        self.check_finished(runner)
        self.assertEqual([call.kwargs["page"] for call in search.call_args_list], [1, 2])
        self.assertEqual(checks, [True, True], "An all-duplicate page stalled comparison until page two")
        duplicate.assert_not_called()
        row, = store.list_records()
        self.assertEqual(row["quality"]["comparisons"][0]["monthly"], 1800)

    def test_historical_only_source_yields_before_searching_next_page(self):
        runner = self.runner("crexi,cbre")
        processed = threading.Event()
        checks = []
        known = store.is_known_address
        save = store.update_record
        historical = _page("cbre", 501, last=False)
        historical_address = historical["candidates"][0]["address"]

        def search(*args, page, **kwargs):
            if page == 1:
                return historical
            checks.append(processed.wait(4))
            return _result("warn", "empty", empty=True)

        def update(*args, **kwargs):
            if kwargs.get("conclusion"):
                processed.set()
            return save(*args, **kwargs)

        with patch.object(crexi, "search_candidates", return_value=_page("crexi", 123)), \
                patch.object(cbre, "search_candidates", side_effect=search), \
                patch.object(crexi, "fetch_broker_info", return_value={"gone": True}), \
                patch.object(store, "is_known_address",
                             side_effect=lambda a: a == historical_address or known(a)), \
                patch.object(store, "update_record", side_effect=update):
            runner.run()
        self.check_finished(runner)
        self.assertEqual(checks, [True])

    def test_cafe_first_page_dispatched_before_last_page_probe_finishes(self):
        runner = self.runner("commercialcafe")
        detail_started = threading.Event()
        checks = []

        def search(*args, page, **kwargs):
            if page == 1:
                return dict(_page("commercialcafe", 101), total_pages=9)
            checks.append(detail_started.wait(5))
            return _result("fail", "offline probe failed", blocked=True)

        def detail(url):
            detail_started.set()
            return {"gone": True}

        with patch.object(commercialcafe, "search_candidates", side_effect=search) as read, \
                patch.object(commercialcafe, "fetch_broker_info", side_effect=detail) as fetch:
            runner.run()
        self.check_finished(runner)
        self.assertEqual(checks, [True], "The first batch was held behind a slow page probe")
        self.assertEqual([c.kwargs["page"] for c in read.call_args_list], [1, 5])
        fetch.assert_called_once()
        key = store.page_key("Birmingham", "AL", 500, 2000, source="commercialcafe")
        self.assertEqual(store.page_seen_set(key), {1})
        self.assertEqual(store.page_limit_get(key), 0)

    def test_page_reader_keeps_one_owner_and_duplicate_addresses_dispatch_once(self):
        runner = self.runner("commercialsearch,crexi")
        ownership = []

        def pages(*args, **kwargs):
            try:
                ownership.append(threading.current_thread())
                yield _page("commercialsearch", 101, 102, last=False)
                ownership.append(threading.current_thread())
                yield _page("commercialsearch", 103)
            finally:
                ownership.append(threading.current_thread())

        with patch.object(commercialsearch, "search_pages", side_effect=pages) as search, \
                patch.object(crexi, "search_candidates", return_value=_page("crexi", 101, 104)), \
                patch.object(crexi, "fetch_broker_info", return_value={"gone": True}) as detail1, \
                patch.object(commercialsearch, "fetch_broker_info", return_value={"gone": True}) as detail2:
            runner.run()
        self.check_finished(runner)
        search.assert_called_once()
        self.assertEqual(len(ownership), 3)
        self.assertEqual(len(set(ownership)), 1)
        self.assertEqual(detail1.call_count + detail2.call_count, 4)
        self.assertEqual(runner.processed, 4)
        self.assertCountEqual([r["address"].split()[0] for r in store.list_records()],
                              ["101", "102", "103", "104"])

    def test_stop_after_dispatch_does_not_mark_page_with_34_unprocessed_cards(self):
        runner = self.runner("crexi,cbre")
        drained_sources = threading.Event()
        release = threading.Event()
        snapshots = []
        entered = set()
        lock = threading.Lock()

        def closed():
            if threading.current_thread().name == "producer":
                drained_sources.set()

        original_updates = store.automatic_record_updates

        @contextmanager
        def hold_processing(ticket=None):
            with lock:
                entered.add(threading.current_thread())
                last = len(entered) == 6
            if last:
                # 第一批六名工人尚未完成，另外 34 条仍留在原页，生产者不能收尾。
                drained_sources.wait(.65)
                snapshots.append(runner.dispatch_status())
                runner.stopped = True
                release.set()
            if not release.wait(15):
                runner.stopped = True
                release.set()
            with original_updates(ticket):
                yield

        # 预读现在发生在写入上下文之前。隔离网络和站点节流，保留工人计数回调。
        def preload(source, url, *, on_start, **kwargs):
            on_start()
            return crexi.fetch_broker_info(url)

        self.enterContext(patch.object(runner, "_source_detail", side_effect=preload))
        pipeline.browser.close_current.side_effect = closed
        with patch.object(crexi, "search_candidates", return_value=_page("crexi", *range(101, 141))), \
                patch.object(cbre, "search_candidates", return_value=_result("warn", "empty", empty=True)), \
                patch.object(store, "automatic_record_updates", hold_processing), \
                patch.object(crexi, "fetch_broker_info", return_value={"gone": True}) as fetch:
            runner.run()
        self.check_finished(runner)
        snapshot, = snapshots
        self.assertEqual(snapshot["dispatched"], 6)
        self.assertEqual(snapshot["queued"], 0)
        self.assertEqual(runner.source_progress.snapshot()["rows"]["crexi"]["candidates"], 40)
        self.assertCountEqual(snapshot["busy"], range(1, 7))
        self.assertEqual(fetch.call_count, 6)
        self.assertEqual(runner.processed, 6)
        key = store.page_key("Birmingham", "AL", 500, 2000, source="crexi")
        self.assertEqual(store.page_seen_set(key), set())

    def test_stop_during_parallel_reads_closes_reader_without_claiming_pages(self):
        runner = self.runner("commercialsearch,crexi")
        entered = threading.Event()
        cancelled = threading.Event()
        ownership = []
        checks = []

        def pages(*args, **kwargs):
            try:
                ownership.append(threading.current_thread())
                entered.set()
                checks.append(cancelled.wait(5))
                yield _page("commercialsearch", 101)
            finally:
                ownership.append(threading.current_thread())

        def cancel(*args, **kwargs):
            checks.append(entered.wait(5))
            runner.stopped = True
            cancelled.set()
            return _page("crexi", 102)

        with patch.object(commercialsearch, "search_pages", side_effect=pages), \
                patch.object(crexi, "search_candidates", side_effect=cancel), \
                patch.object(crexi, "fetch_broker_info") as detail1, \
                patch.object(commercialsearch, "fetch_broker_info") as detail2:
            runner.run()
        self.check_finished(runner)
        self.assertEqual(checks, [True, True])
        self.assertEqual(len(ownership), 2)
        self.assertIs(ownership[0], ownership[1])
        self.assertFalse(ownership[0].is_alive())
        detail1.assert_not_called()
        detail2.assert_not_called()
        self.assertEqual(store.list_records(), [])
        for source in ("crexi", "commercialsearch"):
            self.assertFalse(store.page_seen_set(store.page_key("Birmingham", "AL", 500, 2000, source=source)))
