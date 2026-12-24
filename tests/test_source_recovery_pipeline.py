"""Offline 403 recovery through real listing generators, queue and worker threads."""
import queue
import threading
import unittest
from unittest.mock import patch

import tests  # Redirect import-time store initialization before importing server modules.
from tests import test_listing_pipeline as fixtures
from tests.test_denied_pipeline import _result, _success
from tests.test_parallel_dispatch import _page
from tests.test_source_outcomes import SOURCES, _key
from server import pipeline, store
from server.source_queue import SourceQueue
from server.source_recovery import SourceRecovery
from server.steps import streetview
from server.steps.cross_lookup import lookup_contact


def _denied():
    return _result("fail", "HTTP 403", blocked=True, http_status=403)


class SourceRecoveryPipelineTests(unittest.TestCase):
    def setUp(self):
        fixtures.ListingPipelineTests.setUp(self)
        self.enterContext(patch.object(pipeline.email_enrich, "after_pass"))

    def runner(self, sources, workers=1, target=30):
        runner = pipeline.TaskRunner("offline-recovery", dict(
            city="Birmingham", state="AL", source=sources, workers=workers, target=target,
            price_min=500, price_max=2000))
        runner._source_recovery = SourceRecovery(delays=(0.02, 0.02))
        return runner

    def finish(self, runner, timeout=8, *, expected_error=None):
        thread = threading.Thread(target=runner.run, daemon=True)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            runner.stopped = True
            thread.join(3)
            self.fail(f"Recovery did not finish: {runner.dispatch_status()}")
        logs = "\n".join(e.get("message", "") for e in runner.history)
        self.assertTrue(runner.done)
        if expected_error:
            self.assertIn(expected_error, logs)
            self.assertNotRegex(logs, "Traceback|任务异常", logs)
        else:
            self.assertNotRegex(logs, "Traceback|读取异常|处理异常|任务异常", logs)
        return logs

    def all_sources(self, workers):
        calls = {}
        details = {}
        for index, source in enumerate(SOURCES):
            feed = pipeline.feed_of(source)[0]
            details[source] = self.enterContext(patch.object(
                feed, "fetch_broker_info", return_value={"gone": True}))
            page = _page(source, 201 + index)
            if hasattr(feed, "search_pages"):
                calls[source] = self.enterContext(patch.object(
                    feed, "search_pages", side_effect=[iter_pages(_denied()), iter_pages(page)]))
            else:
                calls[source] = self.enterContext(patch.object(
                    feed, "search_candidates", side_effect=[_denied(), page]))
        runner = self.runner(",".join(SOURCES), workers)
        logs = self.finish(runner)
        self.assertNotIn("采集未完成", logs)
        self.assertCountEqual([r["source"] for r in store.list_records()], SOURCES)
        self.assertEqual(runner.processed, len(SOURCES))
        for source, call in calls.items():
            with self.subTest(source=source, workers=workers):
                self.assertEqual(call.call_count, 2)
                if not hasattr(pipeline.feed_of(source)[0], "search_pages"):
                    self.assertEqual([c.kwargs["page"] for c in call.call_args_list], [1, 1])
                details[source].assert_called_once()
                self.assertEqual(store.page_seen_set(_key(source)), {1})
                row = runner.source_progress.snapshot()["rows"][source]
                self.assertNotIn("403", row["issue"])
        pipeline.smarty.verify_address.assert_not_called()

    def test_seven_sources_recover_with_one_worker(self):
        self.all_sources(1)

    def test_seven_sources_recover_with_three_workers(self):
        self.all_sources(3)

    def test_seven_sources_recover_with_six_workers(self):
        self.all_sources(6)

    def test_reopened_scroll_reader_replays_but_does_not_redispatch_page_one(self):
        source = "commercialsearch"
        feed = pipeline.feed_of(source)[0]
        reads = []

        def pages(*args, **kwargs):
            reads.append(1)
            yield _page(source, 301, last=False)
            reads.append(2)
            yield _denied() if len(reads) == 2 else _page(source, 302)

        with patch.object(feed, "search_pages", side_effect=pages), \
                patch.object(feed, "fetch_broker_info", return_value={"gone": True}) as detail:
            runner = self.runner(source)
            self.finish(runner)
        self.assertEqual(reads, [1, 2, 1, 2])
        self.assertEqual(detail.call_count, 2)
        self.assertEqual(len(store.list_records()), 2)
        self.assertEqual(store.page_seen_set(_key(source)), {1, 2})

    def test_repeated_denial_does_not_commit_page_two(self):
        source = "crexi"
        first = _page(source, 305, last=False)
        read_first = threading.Event()

        def search(*args, page, **kwargs):
            if page == 1:
                return first
            if not read_first.wait(2):
                raise RuntimeError("first page never dispatched")
            return _denied()

        def detail(url):
            read_first.set()
            return {"gone": True}

        with patch.object(pipeline.crexi, "search_candidates", side_effect=search) as read, \
                patch.object(pipeline.crexi, "fetch_broker_info", side_effect=detail):
            runner = self.runner(source)
            logs = self.finish(runner)
        self.assertIn("采集未完成", logs)
        self.assertEqual([c.kwargs["page"] for c in read.call_args_list], [1, 2, 2, 2])
        self.assertEqual(store.page_seen_set(_key(source)), {1})
        self.assertEqual(len(store.list_records()), 1)

    def test_delayed_comparison_still_blocks_conflicting_same_suite_before_paid_checks(self):
        ready = threading.Event()
        observed = []

        def detail(url):
            ready.set()
            return {"spaces": [fixtures.suite(101, 800, 1250)]}

        def other(*args, **kwargs):
            if not observed:
                observed.append("denied")
                return _denied()
            observed.append(ready.wait(2))
            other_page = _page("cbre", 123)
            other_page["candidates"][0]["spaces"] = [fixtures.suite(101, 800, 1800)]
            return other_page

        with patch.object(pipeline.crexi, "search_candidates", return_value=_page("crexi", 123)), \
                patch.object(pipeline.crexi, "fetch_broker_info", side_effect=detail) as original, \
                patch.object(pipeline.cbre, "search_candidates", side_effect=other), \
                patch.object(pipeline.cbre, "fetch_broker_info") as duplicate:
            self.finish(self.runner("crexi,cbre", 3))
        self.assertEqual(observed, ["denied", True])
        original.assert_called_once()
        duplicate.assert_not_called()
        row, = store.list_records()
        self.assertEqual(row["conclusion"], "不通过")
        self.assertEqual(row["quality"]["comparisons"][0]["monthly"], 1800)
        pipeline.smarty.verify_address.assert_not_called()
        pipeline.streetview.check_street_view.assert_not_called()
        pipeline.deepseek_client.check_office_photos.assert_not_called()

    def test_single_worker_lets_another_source_run_before_same_detail_recovers(self):
        runner = self.runner("crexi,cbre")
        now = [0]
        runner._source_recovery = SourceRecovery(clock=lambda: now[0], delays=(60, 180))
        order = []

        def denied_then_gone(url):
            order.append(url)
            return _denied() if len(order) == 1 else {"http_status": 404, "gone": True}

        def healthy(url):
            order.append(url)
            now[0] += 61
            return {"gone": True}

        with patch.object(pipeline.crexi, "search_candidates", return_value=_page("crexi", 401)), \
                patch.object(pipeline.cbre, "search_candidates", return_value=_page("cbre", 402)), \
                patch.object(pipeline.crexi, "fetch_broker_info", side_effect=denied_then_gone), \
                patch.object(pipeline.cbre, "fetch_broker_info", side_effect=healthy):
            self.finish(runner)
        self.assertEqual([url.split("/")[-1] for url in order], ["401", "402", "401"])
        self.assertEqual(runner.processed, 2)
        self.assertEqual(len(store.list_records()), 2)
        pipeline.smarty.verify_address.assert_not_called()
        pipeline.streetview.check_street_view.assert_not_called()

    def test_reaching_target_cancels_deferred_detail_without_another_probe(self):
        runner = self.runner("cbre,crexi", workers=2, target=1)
        runner._source_recovery = SourceRecovery(delays=(600,))
        healthy = dict(_success("crexi", 419), total_pages=1)
        healthy["candidates"][0]["use_type"] = "Office"
        # 先确认 CBRE 真正挂起，再释放可直接核查的卡片，避免依赖线程调度顺序。
        parked = threading.Event()

        class ObservedQueue(SourceQueue):
            def defer(self, candidate, **kwargs):
                super().defer(candidate, **kwargs)
                if candidate.get("source") == "cbre":
                    parked.set()

        def after_cooldown(*args, **kwargs):
            parked.wait(2)
            return healthy

        with patch.object(pipeline, "SourceQueue", ObservedQueue), \
                patch.object(pipeline.cbre, "search_candidates", return_value=_page("cbre", 418)), \
                patch.object(pipeline.crexi, "search_candidates", side_effect=after_cooldown), \
                patch.object(pipeline.cbre, "fetch_broker_info", return_value=_denied()) as denied, \
                patch.object(pipeline.crexi, "fetch_broker_info", return_value={}):
            self.finish(runner, timeout=4)
        self.assertTrue(parked.is_set())
        self.assertEqual(runner.approved, 1)
        denied.assert_called_once()
        self.assertEqual(store.page_seen_set(_key("cbre")), set())
        pipeline.smarty.verify_address.assert_called_once()

    def test_stop_while_every_list_is_cooling_returns_without_another_request(self):
        runner = self.runner("cbre,crexi", 3)
        runner._source_recovery = SourceRecovery(delays=(600,))
        both = threading.Event()
        notify = runner._cooling

        def cooling(*args):
            notify(*args)
            if all(runner._source_recovery.peek(s) for s in ("crexi", "cbre")):
                both.set()

        with patch.object(runner, "_cooling", side_effect=cooling), \
                patch.object(pipeline.cbre, "search_candidates", return_value=_denied()) as first, \
                patch.object(pipeline.crexi, "search_candidates", return_value=_denied()) as second:
            thread = threading.Thread(target=runner.run, daemon=True)
            thread.start()
            try:
                self.assertTrue(both.wait(3))
            finally:
                runner.stopped = True
                thread.join(3)
            self.assertFalse(thread.is_alive())
        first.assert_called_once()
        second.assert_called_once()
        self.assertEqual(store.list_records(), [])

    def test_sixty_cooled_candidates_make_room_for_a_healthy_source(self):
        now = [0]
        policy = SourceRecovery(clock=lambda: now[0], delays=(60,))
        q = SourceQueue(policy, "crexi", maxsize=60)
        for number in range(60):
            q.put({"source": "crexi", "number": number}, block=False)
        reader = policy.read("crexi", _denied)
        next(reader)
        reader.close()
        with self.assertRaises(queue.Empty):
            q.get(block=False)
        q.put({"source": "cbre"}, block=False)
        self.assertEqual(q.get(block=False)["source"], "cbre")
        self.assertEqual(q.qsize(), 60)
        now[0] += 61
        self.assertEqual([q.get(block=False)["number"] for _ in range(60)], list(range(60)))
        self.assertTrue(q.empty())

    def test_producer_failure_cancels_preloaded_candidate_waiting_for_comparison(self):
        runner = self.runner("crexi,cbre", 2)
        runner._source_recovery = SourceRecovery(delays=(600,))
        deferred = threading.Event()
        release_read = threading.Event()
        checked = []
        original_has_record = store.has_record_for_address
        original_defer = SourceQueue.defer

        def defer(q, candidate):
            original_defer(q, candidate)
            if (candidate.get("_awaiting_round") and "_preloaded_detail" in candidate
                    and not candidate["_round_ready"].is_set()):
                deferred.set()

        def check(address, *args, **kwargs):
            if threading.current_thread().name == "producer" and address.startswith("502 "):
                checked.append(deferred.wait(2))
                release_read.set()
                raise RuntimeError("offline producer failure")
            return original_has_record(address, *args, **kwargs)

        with patch.object(pipeline.crexi, "search_candidates", return_value=_page("crexi", 501, 502)), \
                patch.object(pipeline.cbre, "search_candidates",
                             side_effect=lambda *a, **kw: (release_read.wait(4), _denied())[1]), \
                patch.object(pipeline.crexi, "fetch_broker_info", return_value={"gone": True}) as detail, \
                patch.object(store, "has_record_for_address", side_effect=check), \
                patch.object(SourceQueue, "defer", defer):
            self.finish(runner, timeout=4, expected_error="处理异常（RuntimeError）")
        self.assertEqual(checked, [True])
        detail.assert_called_once()
        self.assertEqual(store.list_records(), [])
        self.assertFalse(store.page_seen_set(_key("crexi")))
        pipeline.smarty.verify_address.assert_not_called()

    def test_connect_exception_in_detail_does_not_leak_into_history_or_worker_log(self):
        runner = self.runner("crexi")
        url = "https://offline-user:fake-secret@example.invalid/path?session=fake-token"
        failure = RuntimeError(f"CONNECT failed HTTP 403 {url}")
        # Exercise the raw-exception path even when a network classifier would sanitize it first.
        with patch.object(pipeline.crexi, "search_candidates", return_value=_page("crexi", 601)), \
                patch.object(pipeline.crexi, "fetch_broker_info", side_effect=failure) as detail, \
                patch.object(pipeline.proxy_runtime, "network_error", return_value=False):
            self.finish(runner, expected_error="候选处理异常")
        detail.assert_called_once()
        debug_log = (pipeline.config.DATA_DIR / "_workers_dbg.log").read_text(encoding="utf-8")
        for text in (str(runner.history), debug_log):
            self.assertIn("RuntimeError", text)
            for sensitive in ("CONNECT failed", "HTTP 403", "fake-secret", "fake-token", url):
                self.assertNotIn(sensitive, text)
        self.assertTrue(runner._source_recovery.available("crexi"))
        self.assertFalse(store.page_seen_set(_key("crexi")))

    def test_optional_contacts_and_photos_cannot_probe_a_restricted_source(self):
        address = "701 Example St, Birmingham, AL 35203"
        url = "https://www.crexi.com/listing/701"
        for case in ("cooling", "verification", "exhausted", "due"):
            with self.subTest(case=case):
                runner = self.runner("crexi")
                now = [0]
                runner._source_recovery = SourceRecovery(
                    clock=lambda: now[0], delays=() if case == "exhausted" else (60,))
                denial = _denied()
                if case == "verification":
                    denial["requires_verification"] = True
                reader = runner._source_recovery.read("crexi", lambda: denial)
                next(reader, None)
                reader.close()
                if case == "due":
                    now[0] = 61
                optional = runner._optional_source_read
                with patch.object(pipeline.crexi, "fetch_broker_info") as fetch, \
                        patch.object(streetview, "stop_requested", return_value=False):
                    self.assertEqual(lookup_contact(address, exclude_source="cbre", source_read=optional), {})
                    photos = streetview.grab_listing_photos(
                        url, "offline", address=address,
                        fetch_detail=lambda link: optional("crexi", lambda: fetch(link)))
                    self.assertEqual(photos, [])
                    fetch.assert_not_called()
                    self.lookup_suites.assert_not_called()


def iter_pages(*pages):
    yield from pages
