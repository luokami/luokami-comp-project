import queue
import threading
import unittest
from concurrent.futures import CancelledError
from unittest.mock import Mock, patch

import tests
from server import browser


class AuxiliaryCancellationTests(unittest.TestCase):
    def setUp(self):
        self.queue = queue.Queue()
        isolated = patch.multiple(
            browser, _aux_queue=Mock(return_value=self.queue), _aux_jobs=set(),
            _stop_event=threading.Event(), close_current=Mock())
        isolated.start()
        self.addCleanup(isolated.stop)

    def start_lane(self, jobs=None):
        jobs = self.queue if jobs is None else jobs
        thread = threading.Thread(target=browser._aux_loop, args=(jobs, "_test"), daemon=True)
        thread.start()

        def finish():
            jobs.put(None)
            thread.join(3)
            self.assertFalse(thread.is_alive())

        self.addCleanup(finish)

    def test_cancelled_queued_job_is_skipped_without_affecting_next_job(self):
        skipped = Mock()
        cancelled = browser.submit(skipped)
        following = browser.submit(browser.current_job_cancelled)
        self.assertTrue(cancelled.cancel())
        self.assertFalse(cancelled.cancel())
        with self.assertRaises(CancelledError):
            cancelled.result()
        self.start_lane()
        self.assertFalse(following.result(timeout=3))
        self.assertFalse(following.cancel())
        self.assertFalse(browser.stop_requested())
        skipped.assert_not_called()

    def test_submit_time_and_proxy_waiting_count_towards_deadline(self):
        skipped = Mock()
        with patch.object(browser, "time") as clock, \
                patch.object(browser.proxy_runtime, "status", return_value={"state": "waiting"}):
            clock.monotonic.side_effect = [100.0, 104.9, 105.0]
            job = browser.submit(skipped)
            with patch.object(job._ev, "wait", return_value=False) as wait:
                with self.assertRaises(TimeoutError):
                    job.result(timeout=5)
                self.assertEqual(wait.call_count, 1)
                self.assertAlmostEqual(wait.call_args.args[0], 0.1)
        self.start_lane()
        self.assertEqual(browser.submit(lambda: 42).result(timeout=3), 42)
        skipped.assert_not_called()
        self.assertFalse(browser.stop_requested())

    def test_running_timeout_is_local_to_one_job_and_lane(self):
        started, inspect = threading.Event(), threading.Event()
        observed = []

        def running():
            started.set()
            inspect.wait(3)
            observed.append((browser.current_job_cancelled(), browser.stop_requested()))

        self.start_lane()
        self.addCleanup(inspect.set)
        job = browser.submit(running)
        self.assertTrue(started.wait(3))
        with self.assertRaises(TimeoutError):
            job.result(timeout=0)
        other = queue.Queue()
        self.start_lane(other)
        with patch.object(browser, "_aux_queue", return_value=other):
            self.assertFalse(browser.submit(browser.current_job_cancelled).result(timeout=3))
        self.assertFalse(browser.current_job_cancelled())
        inspect.set()
        self.assertFalse(browser.submit(browser.current_job_cancelled).result(timeout=3))
        self.assertEqual(observed, [(True, False)])
        with self.assertRaises(TimeoutError):
            job.result()
        browser.close_current.assert_not_called()

    def test_deadline_cancels_running_job_before_caller_requests_result(self):
        started, release = threading.Event(), threading.Event()
        observed = []

        def running():
            started.set()
            release.wait(3)
            observed.append(browser.current_job_cancelled())
            return "late"

        self.start_lane()
        self.addCleanup(release.set)
        job = browser.submit(running)
        self.assertTrue(started.wait(3))
        job.set_deadline(0.1)
        self.assertTrue(job._ev.wait(2))
        self.assertFalse(browser.stop_requested())
        release.set()
        self.assertFalse(browser.submit(browser.current_job_cancelled).result(timeout=3))
        self.assertEqual(observed, [True])
        with self.assertRaises(TimeoutError):
            job.result()

    def test_late_completion_is_rejected_even_if_timer_callback_is_delayed(self):
        with patch.object(browser, "time") as clock, patch.object(threading, "Timer") as timer:
            clock.monotonic.side_effect = [100.0, 102.0, 104.0, 106.0]
            job = browser.submit(lambda: "late")
            job.set_deadline(5)
            self.assertEqual(timer.call_args.args[0], 3)
            self.start_lane()
            self.assertTrue(job._ev.wait(3))
            with self.assertRaises(TimeoutError):
                job.result()
            timer.return_value.cancel.assert_called_once()

    def test_timers_exit_on_completion_and_cancellation(self):
        ready = browser.submit(lambda: 42)
        cancelled = browser.submit(Mock())
        for job in (ready, cancelled):
            job.set_deadline(60)
        timers = [ready._timer, cancelled._timer]
        self.assertTrue(cancelled.cancel())
        self.start_lane()
        self.assertEqual(ready.result(timeout=3), 42)
        ready.set_deadline(0)
        self.assertEqual(ready.result(), 42)
        with self.assertRaises(CancelledError):
            cancelled.result()
        for timer in timers:
            timer.join(2)
            self.assertFalse(timer.is_alive())

    def test_expired_queued_job_cannot_start_even_when_timer_is_delayed(self):
        skipped = Mock()
        with patch.object(browser, "time") as clock, patch.object(threading, "Timer"):
            clock.monotonic.side_effect = [100.0, 102.0, 106.0]
            job = browser.submit(skipped)
            job.set_deadline(5)
            self.start_lane()
            self.assertTrue(job._ev.wait(3))
            with self.assertRaises(TimeoutError):
                job.result()
        skipped.assert_not_called()

    def test_immediate_reset_does_not_revive_running_or_queued_jobs(self):
        started, inspect = threading.Event(), threading.Event()
        observed, skipped = [], Mock()

        def running():
            started.set()
            inspect.wait(3)
            observed.append(browser.current_job_cancelled())

        self.start_lane()
        self.addCleanup(inspect.set)
        current = browser.submit(running)
        self.assertTrue(started.wait(3))
        queued = browser.submit(skipped)
        browser.request_stop()
        self.assertTrue(browser.stop_requested())
        stopped = browser.submit(skipped)
        browser.reset_stop()
        self.assertFalse(browser.stop_requested())
        for job in (current, queued, stopped):
            with self.assertRaises(CancelledError):
                job.result(timeout=0)
        inspect.set()
        self.assertFalse(browser.submit(browser.current_job_cancelled).result(timeout=3))
        self.assertEqual(observed, [True])
        skipped.assert_not_called()

    def test_completed_error_is_not_replaced_by_late_cancellation(self):
        self.start_lane()
        job = browser.submit(Mock(side_effect=ValueError("failed")))
        with self.assertRaisesRegex(ValueError, "failed"):
            job.result(timeout=3)
        self.assertFalse(job.cancel())
        with self.assertRaisesRegex(ValueError, "failed"):
            job.result(timeout=0)
