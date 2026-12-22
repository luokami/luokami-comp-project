"""失去响应的只读详情不得卡住停止/收尾，也不得污染下一条。"""
import threading
import time
import unittest
from unittest.mock import patch
import tests
from server import browser, pipeline
from server.detail_lane import DetailLane


class DetailLaneTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(browser, "stop_requested", return_value=False))
        self.cleanup = self.enterContext(patch.object(browser, "close_current"))
        self.runner = pipeline.TaskRunner("lane-test", {"source": "crexi"})
        self.runner._detail_pools_enabled = True
        self.addCleanup(self.runner._close_detail_pools)

    def test_cancel_exits_even_if_underlying_reader_does_not(self):
        entered, release = threading.Event(), threading.Event()
        errors = []

        def caller():
            try:
                self.runner._run_in_detail_lane("crexi", lambda: entered.set() or release.wait(5))
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=caller)
        thread.start()
        self.assertTrue(entered.wait(1))
        lane = self.runner._detail_pools["crexi"]
        self.runner.stopped = True
        thread.join(.6)
        try:
            self.assertFalse(thread.is_alive())
            self.assertIsInstance(errors[0], browser.ReadDeadlineExceeded)
            self.assertTrue(lane.thread.daemon)
            with self.assertRaises(browser.ReadDeadlineExceeded):
                self.runner._run_in_detail_lane("crexi", lambda: "must not execute")
        finally:
            release.set()
            thread.join(1)
            lane.thread.join(1)
        self.cleanup.assert_called_once()

    def test_read_deadline_releases_waiter_and_late_result_is_not_reused(self):
        release = threading.Event()
        with patch.object(browser, "DETAIL_READ_SECONDS", .05):
            # 队列等待预算与实际读取预算相同，测试不必睡 90 秒。
            with patch.object(browser, "read_scope") as scope:
                scope.return_value.__enter__.return_value = {"deadline": time.monotonic() + .05}
                with self.assertRaises(browser.ReadDeadlineExceeded):
                    self.runner._run_in_detail_lane("crexi", lambda: release.wait(2) or "late")
        lane = self.runner._detail_pools["crexi"]
        release.set()
        lane.thread.join(1)
        self.assertEqual(self.runner._run_in_detail_lane("crexi", lambda: "next"), "next")

    def test_cleanup_happens_on_owner_thread_and_existing_crexi_profile_is_used(self):
        self.assertEqual(self.runner._run_in_detail_lane("crexi", browser._profile_dir), browser.config.CHROME_PROFILE_DIR)
        seen = self.runner._run_in_detail_lane("crexi", threading.get_ident)
        self.runner._close_detail_pools()
        self.assertNotEqual(seen, threading.get_ident())
        self.cleanup.assert_called_once()

    def test_closed_lane_rejects_new_work_and_cancels_queued_jobs(self):
        entered, release = threading.Event(), threading.Event()
        lane = DetailLane("isolated", self.cleanup)
        first = lane.submit(lambda: entered.set() or release.wait(2))
        self.assertTrue(entered.wait(1))
        queued = lane.submit(lambda: "must not run")
        lane.close()
        self.assertTrue(queued.cancelled())
        with self.assertRaises(RuntimeError):
            lane.submit(lambda: None)
        release.set()
        lane.thread.join(1)
        self.assertTrue(first.done())

    def test_other_source_keeps_own_profile_and_exception_is_not_hidden(self):
        profile = self.runner._run_in_detail_lane("loopnet", browser._profile_dir)
        self.assertEqual(profile.name, browser.config.CHROME_PROFILE_DIR.name + "_d_loopnet")
        with self.assertRaisesRegex(ValueError, "parse"):
            self.runner._run_in_detail_lane("loopnet", lambda: (_ for _ in ()).throw(ValueError("parse")))

    def test_result_arriving_during_last_wait_after_deadline_is_rejected(self):
        with patch.object(browser, "read_scope") as scope:
            scope.return_value.__enter__.return_value = {"deadline": time.monotonic() + .02}
            with self.assertRaises(browser.ReadDeadlineExceeded):
                self.runner._run_in_detail_lane("crexi", lambda: time.sleep(.055) or "late")

    def test_old_profile_remains_quarantined_across_runners(self):
        release, entered = threading.Event(), threading.Event()
        first = DetailLane("old", self.cleanup, resource="same-profile")
        first.submit(lambda: entered.set() or release.wait(2))
        self.assertTrue(entered.wait(1))
        first.close()
        try:
            with self.assertRaises(RuntimeError):
                DetailLane("new", self.cleanup, resource="same-profile")
        finally:
            release.set()
            first.thread.join(1)
        second = DetailLane("new", self.cleanup, resource="same-profile")
        second.close(timeout=1)
