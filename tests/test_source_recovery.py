"""Offline task-wide denial, cooldown, and recovery tests."""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.utils import formatdate
from unittest.mock import Mock

import tests
from server.source_recovery import Cooling, SourceRecovery


def denied(code=403, **fields):
    return dict(status="fail", blocked=True, http_status=code, **fields)


OK = {"status": "pass", "http_status": 200}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.wall = 1_800_000_000
        self.policy = SourceRecovery(clock=lambda: self.now, wall_clock=lambda: self.wall)

    def finish(self, reader):
        with self.assertRaises(StopIteration) as done:
            next(reader)
        return done.exception.value

    def test_early_resume_yields_without_request_or_log_then_retries_same_page(self):
        requests = []
        results = iter([denied(), OK])
        waiting, recovered = Mock(), Mock()

        def page():
            requests.append(17)
            return next(results)

        reader = self.policy.read("a", page, on_cooling=waiting, on_recovered=recovered)
        pause = next(reader)
        self.assertEqual(pause, Cooling("a", 70, "HTTP 403", 1))
        self.now = 69.99
        self.assertEqual(next(reader), pause)
        waiting.assert_called_once_with(pause)
        self.assertEqual(requests, [17])
        self.assertEqual(self.finish(self.policy.read("b", lambda: OK)), OK)
        self.now = pause.resume_at
        self.assertIsNone(self.policy.peek("a"))
        self.assertEqual(self.finish(reader), OK)
        self.assertEqual(requests, [17, 17])
        recovered.assert_called_once_with()
        self.assertIsNone(self.policy.failure("a"))

    def test_retry_after_seconds_date_and_malformed_values(self):
        for index, (value, delay) in enumerate((
                ("121", 121), (91, 91), ("0", 60), ("bad", 60),
                (formatdate(self.wall + 245, usegmt=True), 245),
                (formatdate(self.wall - 150, usegmt=True), 60))):
            with self.subTest(value=value):
                reader = self.policy.read(str(index), lambda: denied(429, retry_after=value))
                self.assertEqual(next(reader), Cooling(str(index), self.now + delay, "HTTP 429", 1))

    def test_unacceptable_retry_after_does_not_get_shortened(self):
        for i, raw in enumerate(["901", "9" * 5000, 10**5000, formatdate(self.wall + 901, usegmt=True)]):
            operation = Mock(return_value=denied(429, retry_after=raw))
            result = self.finish(self.policy.read(str(i), operation))
            self.assertTrue(result["recovery_exhausted"])
            self.assertEqual(result["http_status"], 429)
            self.assertEqual(self.finish(self.policy.read(str(i), operation)), result)
            operation.assert_called_once_with()

    def test_explicit_auth_or_captcha_stops_other_requests_for_source(self):
        for i, result in enumerate([denied(401), denied(auth_required=True), denied(requires_verification=True),
                                    {"http_status": 200, "requires_verification": True}]):
            operation = Mock(return_value=result)
            terminal = self.finish(self.policy.read(str(i), operation))
            self.assertTrue(terminal["blocked"])
            self.assertEqual(terminal["http_status"], result["http_status"])
            self.assertIsNone(self.policy.peek(str(i)))
            self.assertEqual(self.policy.failure(str(i)), terminal)
            self.assertEqual(self.finish(self.policy.read(str(i), operation)), terminal)
            operation.assert_called_once_with()

    def test_no_retry_on_unknown_block_or_exception_text(self):
        for result in [denied("403"), {"blocked": True, "message": "HTTP 403"},
                       {"http_status": 200, "blocked": True},
                       {"status": "fail", "message": "CONNECT 403 / ERR_TUNNEL_CONNECTION_FAILED"}]:
            operation = Mock(return_value=result)
            self.assertEqual(self.finish(self.policy.read("a", operation)), result)
            operation.assert_called_once_with()
        with self.assertRaisesRegex(ConnectionError, "403"):
            next(self.policy.read("a", Mock(side_effect=ConnectionError("CONNECT 403"))))
        self.assertIsNone(self.policy.peek("a"))

    def test_budget_persists_across_operations_and_retains_last_denial(self):
        for attempt, delay in enumerate((60, 180), start=1):
            reader = self.policy.read("a", Mock(side_effect=[denied(), {"address": "123 Main"}]))
            pause = next(reader)
            self.assertEqual((pause.resume_at, pause.attempt), (self.now + delay, attempt))
            self.now = pause.resume_at
            self.assertEqual(self.finish(reader)["address"], "123 Main")
        result = self.finish(self.policy.read("a", lambda: denied(429, message="limited")))
        self.assertTrue(result["recovery_exhausted"])
        self.assertEqual((result["http_status"], result["message"]), (429, "limited"))
        result["http_status"] = 200
        blocked = self.finish(self.policy.read("a", lambda: self.fail("over budget")))
        self.assertEqual(blocked["http_status"], 429)
        self.assertTrue(blocked["blocked"])
        self.assertIsNone(self.policy.peek("a"))

    def test_cancelled_cooling_does_not_issue_probe_or_consume_new_attempt(self):
        stop = threading.Event()
        operation = Mock(return_value=denied())
        reader = self.policy.read("a", operation, cancelled=stop.is_set)
        pause = next(reader)
        stop.set()
        self.now = pause.resume_at
        self.assertIsNone(self.finish(reader))
        operation.assert_called_once_with()
        self.assertEqual(self.finish(self.policy.read("a", lambda: OK)), OK)

    def test_closed_reader_leaves_no_probe_orphaned(self):
        first = self.policy.read("a", lambda: denied())
        self.now = next(first).resume_at
        first.close()
        second = self.policy.read("a", lambda: denied())
        self.now = next(second).resume_at
        second.close()
        self.assertIsNone(self.policy.peek("a"))
        self.assertEqual(self.finish(self.policy.read("a", lambda: OK)), OK)

    def test_single_half_open_probe_with_waiting_reader(self):
        barrier = threading.Barrier(2, timeout=4)
        responses = iter([denied(), OK])

        def fetch():
            response = next(responses)
            if response is OK:
                barrier.wait()
                barrier.wait()
            return response

        first = self.policy.read("a", fetch)
        operation = Mock(return_value={"address": "123 Main"})
        waiting = Mock()
        other = self.policy.read("a", operation, on_cooling=waiting)
        pause = next(first)
        self.assertEqual(next(other), pause)
        self.now = pause.resume_at
        with ThreadPoolExecutor(1) as worker:
            probe = worker.submit(self.finish, first)
            barrier.wait()
            try:
                self.assertFalse(self.policy.available("a"))
                self.assertGreater(next(other).resume_at, self.now)
                self.assertEqual(next(other), self.policy.peek("a"))
                waiting.assert_called_once_with(pause)
                operation.assert_not_called()
            finally:
                barrier.wait()
            self.assertEqual(probe.result(timeout=4), OK)
        self.assertEqual(self.finish(other)["address"], "123 Main")
        operation.assert_called_once_with()

    def test_prior_inflight_success_does_not_unlock_and_denials_share_budget(self):
        barrier = threading.Barrier(3, timeout=4)

        def delayed(value):
            barrier.wait()
            barrier.wait()
            return value

        with ThreadPoolExecutor(2) as pool:
            old = pool.submit(self.finish, self.policy.read("a", lambda: delayed(OK)))
            other = pool.submit(next, self.policy.read("a", lambda: delayed(denied(429, retry_after="92"))))
            barrier.wait()
            current = self.policy.read("a", Mock(side_effect=[denied(), denied(), OK]))
            pause = next(current)
            barrier.wait()
            self.assertEqual(old.result(timeout=4), OK)
            extended = other.result(timeout=4)
        self.assertEqual(extended.attempt, 1)
        self.assertEqual(extended.resume_at, self.now + 92)
        self.assertEqual(self.policy.peek("a"), extended)
        self.now = pause.resume_at
        self.assertEqual(next(current), extended)
        self.now = extended.resume_at
        pause = next(current)
        self.assertEqual(pause.attempt, 2)
        self.now = pause.resume_at
        self.assertEqual(self.finish(current), OK)

    def test_late_retry_after_during_probe_cannot_be_shortened_or_charged_twice(self):
        for key, outcome in (("a", OK), ("b", denied())):
            barrier = threading.Barrier(2, timeout=4)

            def delayed():
                barrier.wait()
                barrier.wait()
                return denied(429, retry_after="450")

            with ThreadPoolExecutor(1) as pool:
                other = pool.submit(next, self.policy.read(key, delayed))
                barrier.wait()

                def probe():
                    barrier.wait()
                    self.assertEqual(other.result(timeout=4).resume_at, self.now + 450)
                    return outcome

                results = iter([lambda: denied(), probe])
                reader = self.policy.read(key, lambda: next(results)())
                self.now = next(reader).resume_at
                if outcome is OK:
                    self.assertEqual(self.finish(reader), OK)
                else:
                    self.assertEqual(next(reader).attempt, 2)
            pause = self.policy.peek(key)
            self.assertEqual((pause.attempt, pause.resume_at), (2, self.now + 450))
            self.now = pause.resume_at
            self.assertEqual(self.finish(self.policy.read(key, lambda: OK)), OK)

    def test_probe_exception_releases_waiters_without_uncontrolled_retry(self):
        reader = self.policy.read("a", Mock(side_effect=[denied(), TimeoutError()]))
        waiting = self.policy.read("a", lambda: self.fail("probe failed"))
        pause = next(reader)
        self.assertEqual(next(waiting), pause)
        self.now = pause.resume_at
        with self.assertRaises(TimeoutError):
            next(reader)
        self.assertIsNone(self.policy.peek("a"))
        self.assertTrue(self.finish(waiting)["recovery_exhausted"])
        self.assertEqual(self.policy.failure("a")["http_status"], 403)

    def test_malformed_probe_releases_waiters_without_exposing_raw_data(self):
        for i, value in enumerate([["fake-secret"], "fake-secret", []]):
            key = str(i)
            reader = self.policy.read(key, Mock(side_effect=[denied(), value]))
            waiting = self.policy.read(key, lambda: self.fail("probe failed"))
            pause = next(reader)
            self.assertEqual(next(waiting), pause)
            self.now = pause.resume_at
            with self.assertRaisesRegex(TypeError, "^来源读取结果必须为 dict 或 None$"):
                next(reader)
            self.assertIsNone(self.policy.peek(key))
            self.assertFalse(self.policy.available(key))
            self.assertTrue(self.finish(waiting)["recovery_exhausted"])

    def test_confirmed_expiry_restores_access_without_reclassifying_listing(self):
        for code, field in [(404, "gone"), (410, "not_found")]:
            key = str(code)
            expired = {"status": "fail", "http_status": code, field: True, "blocked": False}
            recovered = Mock()
            self.assertTrue(self.policy.available(key))
            reader = self.policy.read(key, Mock(side_effect=[denied(), expired]), on_recovered=recovered)
            pause = next(reader)
            self.assertFalse(self.policy.available(key))
            self.now = pause.resume_at
            self.assertIsNone(self.policy.peek(key))
            self.assertFalse(self.policy.available(key))
            self.assertEqual(self.finish(reader), expired)
            recovered.assert_called_once_with()
            self.assertIsNone(self.policy.failure(key))
            self.assertTrue(self.policy.available(key))
            self.assertEqual(self.finish(self.policy.read(key, lambda: OK)), OK)

    def test_unconfirmed_probe_never_announces_recovery(self):
        for i, value in enumerate([None, denied(401), denied(requires_verification=True),
                                   {"status": "fail", "http_status": 404},
                                   {"status": "fail", "http_status": 410, "blocked": True, "gone": True},
                                   {"status": "fail", "http_status": 500}]):
            recovered = Mock()
            reader = self.policy.read(str(i), Mock(side_effect=[denied(), value]), on_recovered=recovered)
            self.now = next(reader).resume_at
            result = self.finish(reader)
            self.assertEqual(result["status"], "fail")
            self.assertTrue(self.policy.failure(str(i))["recovery_exhausted"])
            recovered.assert_not_called()
