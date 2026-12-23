"""Bounded, offline regressions for the single-source producer and worker pool."""
import queue
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

import tests  # Isolate config and the import-time store initialization first.
from tests import test_listing_pipeline as fixtures
from tests.test_backup_pipeline import _OfflineQueue
from tests.test_denied_pipeline import _result
from tests.test_parallel_dispatch import _page
from server import browser, pipeline, proxy_runtime, store
from server.shared_pacing import SharedPacing
from server.steps import cbre, loopnet


class NetworkWaitTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network")))
        self.runtime = proxy_runtime._Runtime()
        self.enterContext(patch.object(proxy_runtime, "_runtime", self.runtime))
        self.enterContext(patch.object(self.runtime, "start_check", side_effect=AssertionError("probe")))

    def _wait(self, state, *, cancel=False, **kwargs):
        entered = threading.Event()
        stop = threading.Event()

        def cancelled():
            entered.set()
            return stop.is_set()

        self.runtime.cancel = cancelled
        self.runtime.info.update(state=state, retry_at=time.time() + 3600)
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.runtime.wait, **kwargs)
            try:
                if cancel:
                    self.assertTrue(entered.wait(1))
                    stop.set()
                self.assertIs(result.result(timeout=1), False)
            finally:
                # Even a regression to an unbounded wait must let the suite exit.
                stop.set()
                with self.runtime.cv:
                    self.runtime.cv.notify_all()

    def test_active_task_bounds_checking_and_waiting(self):
        for state in ("checking", "waiting"):
            with self.subTest(state=state):
                self._wait(state, timeout=0.04)

    def test_default_wait_has_a_deadline(self):
        with patch.object(proxy_runtime, "NETWORK_WAIT_SECONDS", 0.04, create=True):
            self._wait("waiting")

    def test_stop_interrupts_long_wait(self):
        self._wait("checking", cancel=True, timeout=30)

    def test_changing_routes_cannot_restart_the_read_budget(self):
        def recover(error, version):
            self.runtime.version += 1
            return True

        # A fourth read would succeed, making an unbounded loop fail fast in CI.
        read = Mock(side_effect=[RuntimeError("net::ERR_CONNECTION_RESET") for _ in range(3)]
                    + [{"status": "pass"}])
        with patch.object(browser, "_tls", threading.local()), \
                patch.object(browser, "_sync_route", side_effect=proxy_runtime.generation), \
                patch.object(proxy_runtime, "recover", side_effect=recover):
            with self.assertRaises(RuntimeError):
                browser.read_with_recovery(read)
        self.assertEqual(read.call_count, 3)


class DetailReadTests(unittest.TestCase):
    """Exercise production timing and cancellation with a virtual monotonic clock."""
    def setUp(self):
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network")))
        self.enterContext(patch.object(proxy_runtime, "_runtime", proxy_runtime._Runtime()))
        self.now = 1000.0
        self.messages = []
        self.stop = threading.Event()
        self.clock = SimpleNamespace(monotonic=lambda: self.now, time=lambda: self.now)
        self.enterContext(patch.object(self.stop, "wait", side_effect=self.advance))
        self.enterContext(patch.multiple(browser, _tls=threading.local(), time=self.clock,
                                         _stop_event=self.stop))

    def advance(self, seconds):
        self.now += seconds
        return self.stop.is_set()

    def report(self, phase):
        self.messages.append((self.now, phase))

    def test_navigation_limits_retries_and_timeout_to_remaining_budget(self):
        page = Mock()

        def fail(url, *, timeout, wait_until):
            self.advance(timeout / 1000)
            raise ValueError("navigation failed")

        page.goto.side_effect = fail
        with browser.read_scope(self.report, timeout=30), self.assertRaises(ValueError):
            browser.goto_retry(page, "https://example.org", timeout=60000, retries=5)
        # The retry pause uses two seconds of the same budget.
        self.assertEqual([c.kwargs["timeout"] for c in page.goto.call_args_list], [25000, 3000])
        self.assertEqual(self.now, 1030)
        self.assertTrue(any("2/2" in msg for _, msg in self.messages))

    def test_cbre_direct_navigation_and_reload_share_the_remaining_budget(self):
        page = Mock()

        def navigate(*args, **kwargs):
            self.advance(20)
            return SimpleNamespace(status=200)

        page.goto.side_effect = navigate
        page.reload.return_value = SimpleNamespace(status=200)
        page.evaluate.side_effect = [False, True]
        with browser.read_scope(self.report, timeout=30):
            self.assertTrue(cbre._open(page, "https://example.org", cbre._DETAIL_READY))
        self.assertEqual(page.goto.call_args.kwargs["timeout"], 25000)
        self.assertEqual(page.reload.call_args.kwargs["timeout"], 10000)

    def test_cbre_navigation_exhausting_deadline_starts_no_more_page_work(self):
        page = Mock()

        def navigate(*args, **kwargs):
            self.advance(1)
            return SimpleNamespace(status=200)

        page.goto.side_effect = navigate
        with browser.read_scope(self.report, timeout=1), self.assertRaises(browser.ReadDeadlineExceeded):
            cbre._open(page, "https://example.org", cbre._DETAIL_READY)
        page.goto.assert_called_once()
        self.assertEqual(page.goto.call_args.kwargs["timeout"], 1000)
        page.wait_for_function.assert_not_called()
        page.evaluate.assert_not_called()
        page.reload.assert_not_called()

    def test_late_partial_result_is_discarded_and_parent_scope_restored(self):
        def read():
            self.advance(5)
            return {"status": "pass", "price": "$1,250/MO", "spaces": []}

        with browser.read_scope(self.report):
            self.assertEqual(browser._read_remaining(), 90)
            with self.assertRaises(browser.ReadDeadlineExceeded):
                with browser.read_scope(None, timeout=4):
                    browser.read_with_recovery(read)
            self.assertEqual(browser._read_remaining(), 85)
            browser.report_read_phase("parent")
        self.assertEqual(self.messages, [(1005, "parent")])
        self.assertIsNone(browser._read_remaining())

    def test_http_denial_after_deadline_still_stops_recovery(self):
        for denial in ({"blocked": True}, {"status": "fail", "message": "HTTP 403"}):
            with self.subTest(denial=denial):
                def read():
                    self.advance(5)
                    browser.note_navigation_error(RuntimeError("net::ERR_CONNECTION_RESET"))
                    return denial

                with browser.read_scope(self.report, timeout=4), \
                        patch.object(proxy_runtime, "recover") as recover:
                    self.assertEqual(browser.read_with_recovery(read), denial)
                recover.assert_not_called()

    def test_loopnet_cooldown_is_preserved_and_counted_down_outside_active_budget(self):
        last = {"t": self.now, "n": 2}
        with patch.multiple(loopnet, _last_req=last, time=self.clock,
                            _load_state=Mock(return_value={"blocks": 0}), _save_state=Mock()), \
                patch.object(loopnet.random, "uniform", return_value=0), \
                browser.read_scope(self.report, timeout=8):
            self.advance(2)
            loopnet._throttle()
            # Two seconds elapsed before the call, so the minimum gap still needs ten.
            self.assertEqual(last, {"t": 1102, "n": 3})
            self.assertEqual(browser._read_remaining(), 6)
            self.advance(6)
            with self.assertRaises(browser.ReadDeadlineExceeded):
                browser._read_remaining()
        cooldown = [(ts, msg) for ts, msg in self.messages if "冷却" in msg]
        for elapsed in range(0, 90, 5):
            self.assertTrue(any(ts == 1012 + elapsed and f"剩余约 {90 - elapsed} 秒" in msg
                                for ts, msg in cooldown), cooldown)

    def test_loopnet_can_record_block_during_cooldown_without_losing_either_counter(self):
        state = {"reqs": 2, "blocks": 0}

        def cooldown(seconds):
            # During this callback the other request still owns the throttle lock.
            pool.submit(loopnet._record_block).result(timeout=1)
            self.assertEqual(state, {"reqs": 2, "blocks": 1})
            self.advance(seconds)

        with patch.multiple(loopnet, _last_req={"t": 0, "n": 2}, time=self.clock,
                            _load_state=state.copy, _save_state=state.update), \
                patch.object(loopnet.random, "uniform", return_value=0), \
                patch.object(browser, "interruptible_sleep", side_effect=cooldown) as pause, \
                ThreadPoolExecutor(max_workers=1) as pool:
            loopnet._throttle()
        pause.assert_called_once_with(90)
        self.assertEqual(state, {"reqs": 3, "blocks": 1})

    def test_stop_interrupts_site_cooldown_without_waiting_for_next_notice(self):
        def stop_after_tick(seconds):
            self.advance(seconds)
            self.stop.set()
            return True

        self.stop.wait.side_effect = stop_after_tick
        with browser.read_scope(self.report, timeout=2):
            with browser.read_wait("限流冷却", 294):
                browser.interruptible_sleep(294)
            self.assertTrue(browser.stop_requested())
            self.assertLessEqual(self.now, 1001)
            self.assertEqual(browser._read_remaining(), 2)

    def test_busy_lock_reports_wait_and_respects_deadline_or_cancellation(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                lock = Mock()
                self.messages.clear()

                def acquire(timeout):
                    self.assertLess(lock.acquire.call_count, 10, "lock wait did not terminate")
                    self.assertLessEqual(timeout, 0.2)
                    self.advance(timeout)
                    return False

                lock.acquire.side_effect = acquire
                start = self.now
                with browser.read_scope(self.report, timeout=10):
                    expected = RuntimeError if cancel else browser.ReadDeadlineExceeded
                    with self.assertRaises(expected):
                        with browser.cooperative_lock(lock, "详情排队",
                                                      lambda: cancel and lock.acquire.call_count >= 2,
                                                      timeout=1):
                            self.fail("entered critical section without acquiring lock")
                    self.assertAlmostEqual(browser._read_remaining(), 10)
                self.assertTrue(any("详情排队" in msg for _, msg in self.messages))
                if cancel:
                    self.assertEqual(lock.acquire.call_count, 2)
                else:
                    self.assertAlmostEqual(self.now - start, 1)
                lock.release.assert_not_called()

    def test_uncontended_lock_is_silent_and_preserves_read_budget(self):
        lock = threading.Lock()
        with browser.read_scope(self.report, timeout=5):
            with browser.cooperative_lock(lock, "等待详情"):
                self.assertTrue(lock.locked())
                self.assertEqual(browser._read_remaining(), 5)
            self.assertFalse(lock.locked())
            self.assertEqual(browser._read_remaining(), 5)
        self.assertEqual(self.messages, [])

    def test_queue_can_outlast_the_active_read_budget_without_consuming_it(self):
        lock = Mock()

        def acquire(timeout):
            self.advance(timeout)
            return lock.acquire.call_count == 7

        lock.acquire.side_effect = acquire
        with browser.read_scope(self.report, timeout=1):
            with browser.cooperative_lock(lock, "等待详情"):
                self.assertGreater(self.now - 1000, 1)
                self.assertAlmostEqual(browser._read_remaining(), 1)
                self.advance(0.5)
            self.assertAlmostEqual(browser._read_remaining(), 0.5)
        lock.release.assert_called_once()

    def test_cancellation_as_lock_is_acquired_releases_it_without_reading(self):
        lock = Mock()

        def acquire(timeout):
            self.stop.set()
            return True

        lock.acquire.side_effect = acquire
        with browser.read_scope(self.report), self.assertRaisesRegex(RuntimeError, "停止"):
            with browser.cooperative_lock(lock, "等待详情", self.stop.is_set):
                self.fail("a cancelled task must not open another page")
        lock.release.assert_called_once()


class SingleSourceStallTests(unittest.TestCase):
    def setUp(self):
        fixtures.ListingPipelineTests.setUp(self)
        self.enterContext(patch.object(proxy_runtime, "_runtime", proxy_runtime._Runtime()))
        self.enterContext(patch.object(pipeline, "queue", SimpleNamespace(
            Queue=_OfflineQueue, Empty=queue.Empty, Full=queue.Full,
        )))
        self.search = self.enterContext(patch.object(pipeline.crexi, "search_candidates"))
        self.detail = self.enterContext(patch.object(
            pipeline.crexi, "fetch_broker_info", return_value={"gone": True},
        ))
        self.key = store.page_key("Birmingham", "AL", 500, 2000, source="crexi")

    def runner(self, workers):
        return pipeline.TaskRunner("offline-stall", {
            "city": "Birmingham", "state": "AL", "price_min": 500, "price_max": 2000,
            "source": "crexi", "workers": workers, "target": 30,
        })

    def check_finished(self, runner):
        messages = "\n".join(event.get("message", "") for event in runner.history)
        self.assertTrue(runner.done)
        self.assertNotRegex(messages, "Traceback|处理异常|读取异常")
        self.assertFalse(runner.dispatch_status()["busy"])
        self.assertFalse(runner.dispatch_status()["searching"])
        pipeline.smarty.verify_address.assert_not_called()
        return messages

    def test_one_worker_starts_detail_while_last_page_probe_is_pending(self):
        runner = self.runner(1)
        detail_started = threading.Event()
        observations = []

        def search(*args, page, **kwargs):
            if page == 1:
                return _page("crexi", 101, last=False)
            observations.append((page, detail_started.wait(2)))
            return _result("warn", "no matches", not_found=True)

        def detail(url):
            detail_started.set()
            return {"gone": True}

        self.search.side_effect = search
        self.detail.side_effect = detail
        with patch.multiple(pipeline.crexi, PAGES_ESTIMATE_UNRELIABLE=True,
                            PAGE_OK_SIGNAL=True, create=True):
            runner.run()
        self.check_finished(runner)
        self.assertEqual(observations, [(2, True)])
        self.assertEqual(runner.processed, 1)
        self.assertEqual(store.page_seen_set(self.key), {1})

    def test_claimed_address_visible_during_wait_then_processed_once(self):
        runner = self.runner(1)
        self.search.return_value = _page("crexi", 101)
        snapshots = []

        def ready(**kwargs):
            if threading.current_thread().name == "worker-1" and not snapshots:
                snapshots.append((runner.dispatch_status(), runner.worker_stats.get(1, {}).copy(),
                                  store.page_seen_set(self.key), self.detail.call_count))
            return True

        with patch.object(proxy_runtime, "wait_ready", side_effect=ready):
            runner.run()
        self.check_finished(runner)
        self.assertEqual(len(snapshots), 1)
        status, worker, seen, reads = snapshots[0]
        self.assertEqual(status["busy"], [1])
        self.assertIn("101 Example St", worker["addr"])
        self.assertIn("网络", worker["last"])
        self.assertFalse(seen)
        self.assertEqual(reads, 0)
        self.detail.assert_called_once()
        self.assertEqual(runner.processed, 1)
        self.assertEqual(store.page_seen_set(self.key), {1})

    def test_network_recovery_replays_only_detail_not_the_candidate(self):
        runner = self.runner(1)
        self.search.return_value = _page("crexi", 101)
        self.detail.side_effect = [RuntimeError("net::ERR_CONNECTION_RESET"), {"gone": True}]
        pipeline.browser.read_scope.side_effect = browser.read_scope

        def recover(error, version, *, timeout):
            proxy_runtime._runtime.version += 1
            return True

        with patch.object(proxy_runtime, "recover", side_effect=recover) as recovery:
            runner.run()
        messages = self.check_finished(runner)
        self.assertIn("详情补抓", messages)
        self.search.assert_called_once()
        recovery.assert_called_once()
        self.assertGreater(recovery.call_args.kwargs["timeout"], 0)
        self.assertLessEqual(recovery.call_args.kwargs["timeout"], 90)
        self.assertEqual(self.detail.call_count, 2)
        self.assertEqual(self.detail.call_args_list[0], self.detail.call_args_list[1])
        self.assertEqual(runner.dispatch_status()["dispatched"], 1)
        self.assertEqual(runner.processed, 1)
        self.assertEqual(len(store.list_records()), 1)
        self.assertEqual(store.page_seen_set(self.key), {1})

    def test_network_failure_after_last_dequeue_does_not_commit_an_empty_queue(self):
        def ready():
            return not threading.current_thread().name.startswith("worker-")

        for workers in (1, 3, 6):
            with self.subTest(workers=workers):
                store.page_reset(self.key)
                self.search.return_value = _page("crexi", 101)
                runner = self.runner(workers)
                with patch.object(proxy_runtime, "wait_ready", side_effect=ready):
                    runner.run()
                self.assertEqual(runner.dispatch_status()["dispatched"], 1)
                self.check_incomplete(runner)

    def test_detail_deadline_keeps_page_retryable_and_worker_takes_next_candidate(self):
        runner = self.runner(1)
        self.search.return_value = _page("crexi", 101, 102)
        pipeline.browser.read_scope.side_effect = browser.read_scope
        now = 1000

        def detail(url):
            nonlocal now
            if self.detail.call_count == 1:
                now += 91
                return {"status": "pass", "price": "$1,250/MO"}
            return {"gone": True}

        self.detail.side_effect = detail
        with patch.object(browser, "time", SimpleNamespace(monotonic=lambda: now)):
            runner.run()
        messages = self.check_finished(runner)
        self.assertIn("详情补抓未完成", messages)
        self.assertIn("采集未完成", messages)
        self.assertNotIn("候选已用尽", messages)
        self.assertEqual(runner.processed, 2)
        self.assertEqual(self.detail.call_count, 2)
        rows = store.list_records()
        self.assertCountEqual([r["conclusion"] for r in rows], ["待重试", "不通过"])
        retry = next(r for r in rows if r["conclusion"] == "待重试")
        self.assertEqual(retry["listing_url"], self.detail.call_args_list[0].args[0])
        self.assertFalse(retry["price"])
        self.assertFalse(store.page_seen_set(self.key))

    def check_incomplete(self, runner):
        messages = self.check_finished(runner)
        self.assertIn("采集未完成", messages)
        self.assertIn("候选处理", messages)
        self.assertNotIn("候选已用尽", messages)
        self.assertFalse(runner.stopped)
        self.assertFalse(store.page_seen_set(self.key))
        self.assertEqual(runner.processed, 0)
        self.detail.assert_not_called()
        self.assertFalse(store.list_records())

    def test_network_failure_releases_producer_blocked_on_full_queue(self):
        for workers in (1, 3, 6):
            with self.subTest(workers=workers):
                store.page_reset(self.key)
                real_reads = pipeline.SourceReads
                with patch.object(pipeline, "SourceReads", side_effect=lambda **kw: real_reads(
                        SharedPacing(False), gaps={}, vendor_gaps={}, jitter=0.0, window_limits={},
                )):
                    runner = self.runner(workers)
                waiting = set()
                lock = threading.Lock()
                blocked = threading.Event()

                class SmallQueue(_OfflineQueue):
                    def __init__(self, maxsize=0):
                        super().__init__(1 if maxsize else 0)

                    def put(self, *args, **kwargs):
                        try:
                            super().put(*args, **kwargs)
                        except queue.Full:
                            with lock:
                                if len(waiting) == workers:
                                    blocked.set()
                            raise

                def ready():
                    name = threading.current_thread().name
                    if not name.startswith("worker-"):
                        return True
                    with lock:
                        waiting.add(name)
                    blocked.wait(4)
                    return False

                self.search.return_value = _page("crexi", *range(101, 101 + workers + 2))
                # 正常批次不会填满工人之外的队列。显式送入超大批次，仍验证满队列退出。
                with patch.object(pipeline, "admit_cards", side_effect=lambda group, cards, size: cards), \
                        patch.object(pipeline.queue, "Queue", SmallQueue), \
                        patch.object(proxy_runtime, "wait_ready", side_effect=ready):
                    thread = threading.Thread(target=runner.run, daemon=True)
                    thread.start()
                    try:
                        self.assertTrue(blocked.wait(3), "Producer did not encounter a full queue")
                        thread.join(2)
                        self.assertFalse(thread.is_alive(), "All workers exited but producer is still blocked")
                    finally:
                        if thread.is_alive():
                            runner.stopped = True
                            blocked.set()
                            thread.join(3)
                self.check_incomplete(runner)
