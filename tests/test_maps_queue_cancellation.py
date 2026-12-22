import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch
import tests
from server import browser, deepseek_client as ai
from server.steps import streetview as sv


class MapsQueueCancellationTests(unittest.TestCase):
    def test_target_completion_cancels_only_its_city_and_rejects_late_submissions(self):
        from server import pipeline
        from concurrent.futures import CancelledError
        group, other = pipeline._MapsJobs(), pipeline._MapsJobs()
        jobs = [browser._Job({}, threading.Event()) for _ in range(6)]
        unrelated = browser._Job({}, threading.Event())
        other.add(unrelated)
        completed = jobs.pop()
        group.add(completed)
        completed._execute(lambda: "saved")
        group.discard(completed)
        with ThreadPoolExecutor(max_workers=6) as pool:
            actions = [pool.submit(group.add, job) for job in jobs]
            actions.append(pool.submit(group.cancel))
            for action in actions:
                action.result(timeout=2)
        for job in jobs:
            with self.assertRaises(CancelledError):
                job.result(timeout=.1)
        self.assertEqual(completed.result(timeout=.1), "saved")
        unrelated._execute(lambda: "unrelated")
        self.assertEqual(unrelated.result(timeout=.1), "unrelated")
        late = browser._Job({}, threading.Event())
        group.add(late)
        with self.assertRaises(CancelledError):
            late.result(timeout=.1)

    def test_progress_updates_the_right_worker_without_leaking_thread_identity(self):
        from server import pipeline
        runner = pipeline.TaskRunner("offline-maps-progress", {"workers": 6})
        runner._maps_progress(4, "Google Maps 按序排队")
        self.assertEqual(runner.history[-1]["worker"], 4)
        self.assertEqual(runner.worker_stats[4]["last"], "Google Maps 按序排队")
        self.assertIsNone(getattr(runner._wid_tls, "wid", None))

    def test_six_workers_fifo_and_cancelled_waiter_never_takes_capture_slot(self):
        entered, release = threading.Event(), threading.Event()
        cancelled = set()
        order, results = [], {}
        local = threading.local()
        def work(i):
            local.number = i
            with sv._maps_slot(str(i)) as pause:
                results[i] = pause
                if pause:
                    return
                order.append(i)
                if i == 0:
                    entered.set()
                    self.assertTrue(release.wait(3))
                time.sleep(.02)
        with patch.object(sv, "_MAPS_CAPTURE_LOCK", threading.Lock()), \
                patch.object(sv, "_MAPS_QUEUE_TIMEOUT", 2), \
                patch.object(sv, "_maps_cooldown", return_value=None), \
                patch.object(sv, "_maps_cancelled", side_effect=lambda: local.number in cancelled), \
                ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(work, 0)]
            self.assertTrue(entered.wait(2))
            for i in range(1, 6):
                futures.append(pool.submit(work, i))
                deadline = time.monotonic() + 2
                while len(sv._MAPS_WAITERS) < i and time.monotonic() < deadline:
                    time.sleep(.002)
                self.assertEqual(len(sv._MAPS_WAITERS), i)
            cancelled.add(2)
            release.set()
            for future in futures:
                future.result(timeout=3)
        self.assertEqual(order, [0, 1, 3, 4, 5])
        self.assertEqual(results[2]["kind"], "stopped")
        self.assertFalse(sv._MAPS_WAITERS)
        self.assertFalse(sv._MAPS_CAPTURE_LOCK.locked())

    def test_cancel_during_progress_does_not_send_ai_request(self):
        cancelled = [False]
        def progress(message):
            cancelled[0] = True
        with patch.object(sv, "_maps_cancelled", side_effect=lambda: cancelled[0]), \
                patch.object(sv, "read_with_recovery", return_value=["a.png"]), \
                patch.object(sv, "dedupe_photos", side_effect=lambda x, **kw: x), \
                patch.object(ai, "compare_images") as compare:
            result = sv.check_street_view("123 Main St", photos=["source.png"], progress=progress)
        self.assertEqual(result["maps_access"]["kind"], "stopped")
        compare.assert_not_called()

    def test_cancelled_job_never_submits_ai_even_if_network_ready(self):
        with patch.object(browser, "current_job_cancelled", return_value=True), \
                patch.object(ai.proxy_runtime, "wait_ready", return_value=True), \
                patch.object(ai.provider_http, "connection") as connection:
            with self.assertRaises(ai.VisionError):
                ai._post_chat({}, {})
        connection.assert_not_called()
