"""多城轮次的冷却交接。真实调度与临时 SQLite，不连接网络。"""
import threading
import time
import unittest
from functools import partial
from types import SimpleNamespace
from unittest.mock import patch

import tests
from server import pipeline, source_queue, store
from server.source_recovery import SourceRecovery
from tests import test_listing_pipeline as fixtures
from tests.test_denied_pipeline import _result


class RollingStateTests(unittest.TestCase):
    setUp = fixtures.ListingPipelineTests.setUp
    cities = ["Birmingham", "Mobile", "Huntsville", "Montgomery", "Tuscaloosa"]
    original = "https://www.loopnet.com/Listing/example/114/"
    later = "https://www.cbre.com/listing/812"

    def exercise(self, *, cancel=False, denied=False, broken_peer=False, denied_list=False):
        runner = pipeline.TaskRunner("offline-rolling", dict(
            scope="state", city="", cities=self.cities, state="AL",
            source="loopnet,cbre,cimls" if denied_list else "loopnet,cbre",
            workers=6, price_min=500, price_max=2000, target=10))
        origin_page = store.page_key(self.cities[0], "AL", 500, 2000, source="loopnet")
        parked, expired, timed_out = threading.Event(), threading.Event(), threading.Event()
        clock = SimpleNamespace(monotonic=lambda: time.monotonic() + (301 if expired.is_set() else 0))
        calls, snapshots, premature = [], [], []
        if denied:
            runner._source_recovery = SourceRecovery(clock=clock.monotonic, delays=(300,), background=True)
        if denied_list:
            # 列表和详情使用同一个模拟时钟，避免列表调度器实际等待 300 秒。
            self.enterContext(patch.object(pipeline, "parallel_batches",
                                           partial(pipeline.parallel_batches, clock=clock.monotonic)))
            def listing(city, *args, **kwargs):
                if not expired.is_set():
                    if city != self.cities[0]:
                        premature.append(city)
                    return _result("fail", "HTTP 403", http_status=403, blocked=True)
                return _result("warn", "end", empty=True)
            self.enterContext(patch.object(pipeline.feed_of("cimls")[0], "search_candidates", side_effect=listing))

        class ObservedQueue(pipeline.SourceQueue):
            def defer(self, candidate, *, read_after=0):
                super().defer(candidate, read_after=read_after)
                if (candidate.get("listing_url") == RollingStateTests.original
                        and (read_after or runner._source_recovery.peek("loopnet"))):
                    parked.set()

        def loopnet(city, *args, **kwargs):
            if parked.is_set() and not expired.is_set():
                premature.append(city)
            if city != self.cities[0]:
                return _result("warn", "end", empty=True)
            return _result("pass", "original", page_ok=True, total_pages=1, candidates=[
                dict(address="114 Example St, Birmingham, AL 35203", listing_url=self.original)])

        def cbre(city, *args, **kwargs):
            if city == self.cities[0]:
                parked.wait(2)
                if broken_peer:
                    raise RuntimeError("offline listing failure")
            if city != self.cities[-1]:
                return _result("warn", "end", empty=True)
            snapshots.append((runner.city_index, store.page_seen_set(origin_page), expired.is_set()))
            if cancel:
                runner.stopped = True
            return _result("pass", "later", page_ok=True, total_pages=1, last_page=True, candidates=[
                dict(address="812 Example St, Tuscaloosa, AL 35401", listing_url=self.later)])

        def detail(source, url, **kwargs):
            calls.append((url, expired.is_set()))
            if url == self.original and not expired.is_set():
                if denied:
                    return _result("fail", "HTTP 403", http_status=403, blocked=True)
                return dict(cooldown_pending=True, read_after=clock.monotonic() + 300)
            if url == self.later:
                # 让后续城市先得到详情读取机会，再推进队列时钟。真实工人不等五分钟。
                expired.set()
            return {"gone": True}

        def timeout():
            timed_out.set()
            runner.stopped = True

        if denied:
            # 只替换传输结果，穿过原有预读、限流、恢复探测和线程交接路径。
            for key in ("loopnet", "cbre"):
                self.enterContext(patch.object(pipeline.feed_of(key)[0], "fetch_broker_info",
                    side_effect=lambda url, source=key, **kw: detail(source, url)))
        else:
            self.enterContext(patch.object(runner, "_source_detail", side_effect=detail))
        timer = threading.Timer(20, timeout)
        timer.start()
        try:
            with patch.object(pipeline, "SourceQueue", ObservedQueue), \
                    patch.object(source_queue, "time", clock), \
                    patch.object(pipeline.loopnet, "search_candidates", side_effect=loopnet), \
                    patch.object(pipeline.cbre, "search_candidates", side_effect=cbre):
                runner._run_state()
        finally:
            timer.cancel()
            timer.join()

        logs = "\n".join(e.get("message", "") for e in runner.history)
        self.assertFalse(timed_out.is_set(), logs)
        if broken_peer:
            self.assertIn("读取异常", logs)
        else:
            self.assertNotIn("读取异常", logs)
        self.assertNotRegex(logs, "执行异常|处理异常|Traceback", logs)
        self.assertTrue(parked.is_set(), logs)
        self.assertEqual(premature, [], logs)
        self.assertTrue(snapshots, logs)
        # 第五城在初始预取范围以外。补充下一窗口时，原页不能被提前记成完整。
        first_index, seen_pages, already_resumed = snapshots[0]
        self.assertGreater(first_index, 1, logs)
        self.assertEqual(seen_pages, set(), logs)
        self.assertFalse(already_resumed, logs)
        self.assertEqual(runner.stopped, cancel, logs)
        if cancel:
            self.assertEqual(calls, [(self.original, False)], logs)
            self.assertEqual(store.page_seen_set(origin_page), set(), logs)
            self.assertEqual(store.list_records(), [], logs)
        else:
            self.assertEqual(calls, [(self.original, False), (self.later, False),
                                     (self.original, True)], logs)
            self.assertEqual(runner.city_index, len(self.cities), logs)
            self.assertCountEqual([(row["listing_url"], row["quality"]["retry_context"]["search_scope"]["city"])
                                   for row in store.list_records()],
                                  [(self.original, self.cities[0]), (self.later, self.cities[-1])], logs)

    def test_move_beyond_initial_window_then_resume_original_once(self):
        self.exercise(cancel=False)

    def test_cancel_after_handoff_keeps_unfinished_page(self):
        self.exercise(cancel=True)

    def test_failed_list_reader_does_not_hold_city_open(self):
        self.exercise(broken_peer=True)

    def test_list_and_detail_cooling_together_allow_handoff(self):
        self.exercise(denied=True, denied_list=True)

    def test_list_only_cooldown_without_queue_moves_to_next_city(self):
        runner = pipeline.TaskRunner("offline-list", dict(
            scope="state", city="", cities=self.cities[:2], state="AL",
            source="cimls,cbre", workers=2, price_min=500, price_max=2000, target=10))
        runner._source_recovery = SourceRecovery(delays=(300,), background=True)
        visits = []

        def available(city, *args, **kwargs):
            visits.append((runner.city_index, city))
            if runner.city_index == 2:
                runner.stopped = True
            return _result("warn", "end", empty=True)

        timer = threading.Timer(10, lambda: setattr(runner, "stopped", True))
        timer.start()
        try:
            with patch.object(pipeline.feed_of("cimls")[0], "search_candidates",
                              return_value=_result("fail", "HTTP 403", http_status=403, blocked=True)) as blocked, \
                    patch.object(pipeline.cbre, "search_candidates", side_effect=available):
                runner._run_state()
        finally:
            timer.cancel()
            timer.join()
        self.assertIn((2, self.cities[1]), visits)
        blocked.assert_called_once()

    def test_http_403_remains_on_hold_until_original_deadline(self):
        self.exercise(denied=True)
