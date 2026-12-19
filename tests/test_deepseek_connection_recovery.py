"""离线模拟 DeepSeek 建连、限流及不确定的传输故障。"""
import unittest
from unittest.mock import call, patch

import tests  # 隔离本地配置和业务库
import httpx

from server import deepseek_client as ai


def response(code=200, **headers):
    return httpx.Response(
        code, request=httpx.Request("POST", "https://example.invalid/chat"),
        headers=headers, json={"choices": [{"message": {"content": "ok"}}]},
    )


class DeepSeekRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.client = self.enterContext(patch.object(ai.httpx, "Client"))
        self.post = self.client.return_value.__enter__.return_value.post
        self.sleep = self.enterContext(patch.object(ai.time, "sleep"))
        self.ready = self.enterContext(patch.object(ai.proxy_runtime, "wait_ready", return_value=True))
        self.url = self.enterContext(patch.object(ai.proxy_runtime, "url", return_value=""))
        self.version = self.enterContext(patch.object(ai.proxy_runtime, "generation", return_value=1))
        self.recover = self.enterContext(patch.object(ai.proxy_runtime, "recover", return_value=True))

    def test_two_failed_handshakes_then_same_step_succeeds_on_new_route(self):
        first = httpx.ConnectTimeout("TLS handshake timeout")
        second = httpx.ConnectError("handshake failed")
        self.post.side_effect = [first, second, response()]
        self.version.side_effect = [4, 5, 6]
        self.url.side_effect = ["http://localhost:8010", "http://localhost:8011", ""]
        self.assertEqual(ai._chat_content([], 100), "ok")
        self.assertEqual(self.recover.call_args_list, [call(first, 4), call(second, 5)])
        self.assertEqual(self.post.call_args_list, [self.post.call_args] * 3)
        self.assertEqual([c.kwargs["proxy"] for c in self.client.call_args_list],
                         ["http://localhost:8010", "http://localhost:8011", None])
        self.assertEqual(sum(c.args[0] for c in self.sleep.call_args_list), 1.5)

    def test_persistent_handshake_failures_are_bounded_and_redacted(self):
        self.post.side_effect = httpx.ConnectError("sample-secret")
        with self.assertRaisesRegex(ai.VisionError, "连接未建立") as caught:
            ai._chat_content([], 100)
        self.assertNotIn("sample-secret", str(caught.exception))
        self.assertEqual(self.post.call_count, 3)
        self.assertEqual(self.recover.call_count, 2)

    def test_no_replay_after_uncertain_transfer_even_after_recovery(self):
        for error in (httpx.ReadTimeout, httpx.ReadError, httpx.WriteTimeout,
                      httpx.WriteError, httpx.RemoteProtocolError):
            with self.subTest(error=error):
                self.post.reset_mock()
                self.post.side_effect = [httpx.ConnectError("tls"), error("sample-secret")]
                with self.assertRaisesRegex(ai.VisionError, "响应不确定") as caught:
                    ai._chat_content([], 100)
                self.assertNotIn("sample-secret", str(caught.exception))
                self.assertEqual(self.post.call_count, 2)

    def test_http_and_proxy_denials_and_certificate_failures_are_not_retried(self):
        for failure in (response(401), response(403), response(503),
                        httpx.ProxyError("407 sample-secret"), httpx.ProxyError("403 sample-secret"),
                        httpx.ConnectError("CERTIFICATE_VERIFY_FAILED sample-secret")):
            with self.subTest(failure=failure):
                self.post.reset_mock()
                self.post.side_effect = [failure]
                with self.assertRaises(ai.VisionError) as caught:
                    ai._chat_content([], 100)
                self.assertNotIn("sample-secret", str(caught.exception))
                self.post.assert_called_once()
                self.recover.assert_not_called()
                self.sleep.assert_not_called()

    def test_rate_limit_and_connection_retry_share_one_budget(self):
        self.post.side_effect = [response(429, **{"Retry-After": "7"}),
                                 httpx.ConnectTimeout("tls"), response(429)]
        with self.assertRaisesRegex(ai.VisionError, "HTTP 429"):
            ai._chat_content([], 100)
        self.assertEqual(self.post.call_count, 3)
        self.recover.assert_called_once()
        self.assertEqual(sum(c.args[0] for c in self.sleep.call_args_list), 8)

    def test_cancel_during_backoff_stops_before_new_post(self):
        for failure in (httpx.ConnectError("tls"), response(429, **{"Retry-After": "20"})):
            with self.subTest(failure=failure):
                self.post.reset_mock()
                self.sleep.reset_mock()
                self.post.side_effect = [failure]
                self.ready.return_value = True
                self.sleep.side_effect = lambda _: setattr(self.ready, "return_value", False)
                with self.assertRaisesRegex(ai.VisionError, "未发起"):
                    ai._post_chat({}, {})
                self.post.assert_called_once()
                self.sleep.assert_called_once_with(0.5)

    def test_cancel_while_queued_or_when_slot_opens_prevents_submission(self):
        for acquired in (False, True):
            with self.subTest(acquired=acquired), patch.object(ai, "_AI_SEM") as sem:
                self.ready.side_effect = [True, False]
                sem.acquire.return_value = acquired
                with self.assertRaisesRegex(ai.VisionError, "未发起"):
                    ai._post_chat({}, {})
                self.client.assert_not_called()
                sem.acquire.assert_called_once_with(timeout=0.5)
                self.assertEqual(sem.release.call_count, int(acquired))

    def test_cancel_during_client_setup_prevents_post(self):
        def cancel_on_enter():
            self.ready.return_value = False
            return self.client.return_value.__enter__.return_value

        self.client.return_value.__enter__.side_effect = cancel_on_enter
        with self.assertRaisesRegex(ai.VisionError, "未发起"):
            ai._post_chat({}, {})
        self.ready.assert_called_with(timeout=0)
        self.post.assert_not_called()
        self.recover.assert_not_called()
        self.client.return_value.__exit__.assert_called_once()

    def test_failed_recovery_does_not_restart_wait_budget(self):
        self.ready.side_effect = [True, True, True, False]
        self.recover.return_value = False
        self.post.side_effect = httpx.ConnectError("tls")
        with self.assertRaises(httpx.ConnectError):
            ai._post_chat({}, {})
        self.ready.assert_called_with(timeout=0)
        self.post.assert_called_once()
        self.sleep.assert_not_called()
