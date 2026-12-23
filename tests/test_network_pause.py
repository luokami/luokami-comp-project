"""离线验证读取失败后的单站暂停。时钟、网络、浏览器均不访问真实服务。"""
import unittest
from unittest.mock import Mock, patch

import tests
from server import browser, request_log
from server.shared_pacing import SharedPacing
from server.source_reads import SourceReads, detail_key
from server.source_recovery import SourceRecovery


class NetworkPauseTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        clock = lambda: self.now
        self.observe = Mock()
        pacing = SharedPacing(False, clock=clock, wall_clock=clock)
        reads = SourceReads(pacing, clock=clock, observer=self.observe)
        self.policy = SourceRecovery(clock=clock, scheduler=reads)
        self.enterContext(patch.object(browser, "_sync_route", return_value=1))
        self.enterContext(patch.object(browser._tls, "navigation_error", None, create=True))
        self.recover = self.enterContext(patch.object(browser.proxy_runtime, "recover", return_value=False))

    def scheduled(self, operation, source="loopnet", cancelled=lambda: False):
        return self.policy.scheduled(source, lambda: browser.read_with_recovery(operation),
                                     cancelled, cache_key=detail_key("listing"))

    def finish(self, reader):
        with self.assertRaises(StopIteration) as done:
            next(reader)
        return done.exception.value

    def test_failed_route_pauses_only_one_site_and_redacts(self):
        failure = RuntimeError("net::ERR_CONNECTION_CLOSED secret")
        with self.assertRaises(browser.NetworkRecoveryFailed) as caught:
            next(self.scheduled(Mock(side_effect=failure)))
        self.recover.assert_called_once()
        self.assertNotIn("secret", str(caught.exception))
        self.assertNotIn("secret", str(self.observe.call_args))
        error = self.observe.call_args.args[2]
        self.assertEqual(error["network_code"], "ERR_CONNECTION_CLOSED")
        self.assertEqual(request_log.classify_error(result=error), "transport")
        self.assertIsNone(self.policy.peek("loopnet"))
        self.assertIsNone(self.policy.failure("loopnet"))

        operation = Mock(return_value={"address": "A"})
        reader = self.scheduled(operation)
        pause = next(reader)
        self.assertEqual(pause.resume_at, 160)
        self.assertEqual(pause.attempt, 0)
        self.assertEqual(pause.reason, "共享冷却")
        operation.assert_not_called()
        self.finish(self.scheduled(lambda: {"address": "B"}, "crexi"))
        self.now += 6.25
        self.finish(self.scheduled(lambda: {"address": "C"}, "cityfeet"))
        self.now = 160
        self.assertEqual(self.finish(reader)["address"], "A")
        operation.assert_called_once()

    def test_unrelated_runtime_error_keeps_normal_gap(self):
        with self.assertRaisesRegex(RuntimeError, "内容解析"):
            next(self.scheduled(Mock(side_effect=RuntimeError("内容解析"))))
        self.recover.assert_not_called()
        self.assertEqual(next(self.scheduled(Mock())).resume_at, 115)

    def test_stop_does_not_publish_extra_pause(self):
        stopped = False

        def operation():
            nonlocal stopped
            stopped = True
            raise RuntimeError("net::ERR_CONNECTION_RESET")

        with self.assertRaises(browser.NetworkRecoveryFailed):
            next(self.scheduled(operation, cancelled=lambda: stopped))
        self.assertEqual(next(self.scheduled(Mock())).resume_at, 115)

    def test_http_forbidden_preserves_retry_after_without_network_recovery(self):
        def forbidden():
            browser.note_navigation_error(RuntimeError("net::ERR_CONNECTION_CLOSED"))
            return {"status": "fail", "blocked": True, "http_status": 403, "retry_after": "240"}

        pause = next(self.scheduled(forbidden))
        self.assertEqual((pause.reason, pause.resume_at, pause.attempt), ("HTTP 403", 340, 1))
        self.recover.assert_not_called()
