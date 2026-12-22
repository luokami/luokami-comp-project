"""复现真实在途读取时的候选空转，不访问网站或业务库。"""
import queue
import threading
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import Mock, patch

import tests
from server.shared_pacing import SharedPacing
from server.source_queue import SourceQueue
from server.source_reads import SourceReads, detail_key
from server.source_recovery import SourceRecovery, ReadDeferred


class DispatchBackpressureTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.clock = lambda: self.now
        self.reads = SourceReads(SharedPacing(False, clock=self.clock), clock=self.clock,
                                 gaps={}, vendor_gaps={}, window_limits={})
        self.recovery = SourceRecovery(clock=self.clock, scheduler=self.reads)
        self.queue = SourceQueue(self.recovery, "loopnet")

    def test_inflight_vendor_read_parks_raw_candidates_but_other_work_continues(self):
        entered, release = threading.Event(), threading.Event()
        result = []

        def operation():
            entered.set()
            if not release.wait(2):
                raise AssertionError("test failed to release reader")
            return {"address": "1 Main St"}

        def read():
            reader = self.recovery.scheduled("loopnet", operation, lambda: False)
            try:
                next(reader)
            except StopIteration as done:
                result.append(done.value)

        worker = threading.Thread(target=read)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            for i in range(6):
                self.queue.put({"source": "loopnet", "listing_url": str(i)})
            self.queue.put({"source": "cityfeet", "listing_url": "same-vendor"})
            self.queue.put({"source": "crexi", "listing_url": "other-vendor"})
            self.queue.put({"source": "loopnet", "_preloaded_detail": {"address": "ready"}})
            self.assertEqual(self.queue.get(False)["listing_url"], "other-vendor")
            self.assertIn("_preloaded_detail", self.queue.get(False))
            for _ in range(30):
                with self.assertRaises(queue.Empty):
                    self.queue.get(False)
            self.assertEqual(self.queue.qsize(), 7)
        finally:
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(result), 1)
        self.assertIn("listing_url", self.queue.get(False))

    def test_internal_wait_does_not_take_slot_window_or_denial_budget(self):
        fetch = Mock(return_value={"address": "1 Main St"})
        delay = lambda: max(0, 112 - self.now)
        reader = self.recovery.scheduled("loopnet", fetch, lambda: False, prepare_read=delay)
        pause = next(reader)
        self.assertEqual(pause.resume_at, 112)
        fetch.assert_not_called()
        self.assertEqual(self.reads._window_hits, {})
        self.assertIsNone(self.recovery.peek("loopnet"))
        self.now = 112
        with self.assertRaises(StopIteration):
            next(reader)
        fetch.assert_called_once()
        self.assertEqual(self.reads._factor.get("loopnet", 1), 1)

    def test_external_local_lock_keeps_all_six_candidates_parked(self):
        for i in range(6):
            self.queue.put({"source": "loopnet", "listing_url": str(i)})
        with self.reads._pacing.try_acquire("loopnet", 0):
            for _ in range(18):
                with self.assertRaises(queue.Empty):
                    self.queue.get(False)
        self.assertEqual(self.queue.qsize(), 6)
        self.assertIn("listing_url", self.queue.get(False))

    def test_vendor_file_contention_is_marked_busy_and_backs_off(self):
        with tempfile.TemporaryDirectory() as root, \
                patch("server.shared_pacing._open_locked", return_value=None):
            pacing = SharedPacing(root)
            with pacing.try_acquire("loopnet", 0, vendor="costar") as slot:
                self.assertFalse(slot.acquired)
                self.assertTrue(slot.busy)
        from server.shared_pacing import Slot

        @contextmanager
        def busy(*args, **kwargs):
            yield Slot(busy=True)

        reader = self.recovery.scheduled("loopnet", Mock(return_value={"address": "1 Main St"}), lambda: False)
        with patch.object(self.reads._pacing, "try_acquire", side_effect=busy):
            for seconds in (1, 2, 4, 5):
                pause = next(reader)
                self.assertEqual(pause.resume_at - self.now, seconds)
                self.now = pause.resume_at
        with self.assertRaises(StopIteration):
            next(reader)
        self.assertEqual(self.reads._busy_backoff, {})

    def test_invalid_plan_releases_only_unstarted_window_reservation(self):
        for started in (False, True):
            with self.subTest(started=started):
                self.setUp()
                self.reads._window_limits = {"costar": (600, 1)}
                pending = ReadDeferred(3)
                pending.started = started
                fetch = Mock(side_effect=[pending, {"address": "1 Main St"}])
                reader = self.recovery.scheduled("loopnet", fetch, lambda: False)
                pause = next(reader)
                self.assertEqual(len(self.reads._window_hits["costar"]), int(started))
                self.now = pause.resume_at
                if started:
                    self.assertEqual(next(reader).resume_at, 610)
                else:
                    with self.assertRaises(StopIteration):
                        next(reader)
                reader.close()

    def test_plan_invalidated_during_probe_preserves_recovery_attempt(self):
        fetch = Mock(side_effect=[{"http_status": 403, "blocked": True},
                                  ReadDeferred(3), {"address": "1 Main St"}])
        reader = self.recovery.scheduled("loopnet", fetch, lambda: False,
                                         cache_key=detail_key("https://www.loopnet.com/1"))
        first = next(reader)
        self.now = first.resume_at
        waiting = next(reader)
        self.assertEqual(waiting.attempt, 0)
        self.assertEqual(self.reads._factor["loopnet"], 2)
        self.assertFalse(self.reads.read_busy("cityfeet"))
        self.now = waiting.resume_at
        with self.assertRaises(StopIteration) as done:
            next(reader)
        self.assertEqual(done.exception.value["address"], "1 Main St")
        self.assertIsNone(self.recovery.peek("loopnet"))
        self.assertIsNone(self.recovery.failure("loopnet"))

    def test_requeue_does_not_reset_loopnet_network_attempt_budget(self):
        from server import pipeline
        runner = pipeline.TaskRunner("offline-budget", {})
        runner._detail_pools_enabled = True
        runner._source_recovery = self.recovery
        state = {}
        with patch.object(runner, "_run_in_detail_lane", side_effect=lambda key, fn: fn()), \
                patch.object(pipeline, "read_with_recovery", side_effect=lambda fn: fn()), \
                patch.object(pipeline.loopnet, "read_delay", return_value=0), \
                patch.object(pipeline.loopnet, "fetch_broker_info", side_effect=[
                    ReadDeferred(3), *[{"status": "fail", "message": "temporary network error"}]
                    * pipeline.MAX_READ_ATTEMPTS]) as fetch:
            first = runner._source_detail("loopnet", "https://www.loopnet.com/1",
                                          defer_busy=True, _read_state=state)
            self.assertTrue(first["cooldown_pending"])
            self.assertEqual(state, {})
            self.now += 3
            for _ in range(2 * pipeline.MAX_READ_ATTEMPTS + 3):
                result = runner._source_detail("loopnet", "https://www.loopnet.com/1",
                                               defer_busy=True, _read_state=state)
                if result.get("cooldown_pending"):
                    self.now = result["read_after"] + 0.01
                elif "预算已用尽" in result.get("message", ""):
                    break
            self.assertIn("预算已用尽", result["message"])
            self.assertEqual(fetch.call_count, pipeline.MAX_READ_ATTEMPTS + 1)
            self.assertEqual(state["attempts"], pipeline.MAX_READ_ATTEMPTS)


if __name__ == "__main__":
    unittest.main()
