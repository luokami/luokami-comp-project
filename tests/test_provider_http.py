"""连接复用/目标隔离回归，所有请求均由 MockTransport 截获。"""
import threading
import unittest
from unittest.mock import Mock, patch

import httpx
import tests
from server import deepseek_client as ai, provider_http as net
from server.steps import smarty


_Client = httpx.Client
ENDPOINT = "https://provider.invalid/v1/chat/completions"


class ProviderConnectionTests(unittest.TestCase):
    def setUp(self):
        net.clear()
        self.addCleanup(net.clear)
        self.mode = self.enterContext(patch.object(net.config, "PROXY_MODE", "auto"))
        self.enterContext(patch.object(net.proxy_runtime, "url", return_value="http://127.0.0.1:8000"))
        self.version = self.enterContext(patch.object(net.proxy_runtime, "generation", return_value=7))
        self.ready = self.enterContext(patch.object(net.proxy_runtime, "wait_ready", return_value=True))
        self.tun = self.enterContext(patch.object(net.proxy_discovery, "tun_active", return_value=True))
        self.recover = self.enterContext(patch.object(net.proxy_runtime, "recover"))
        self.calls = []
        self.clients = []
        self.handler = lambda request, proxy: httpx.Response(404 if request.url.path == "/" else 200,
                                                           json={"ok": True})

        def factory(**kwargs):
            proxy = kwargs["proxy"]

            def dispatch(request):
                self.calls.append((proxy, request))
                return self.handler(request, proxy)

            kwargs.pop("proxy")
            client = _Client(transport=httpx.MockTransport(dispatch), **kwargs)
            self.clients.append(client)
            return client

        self.factory = self.enterContext(patch.object(net.httpx, "Client", side_effect=factory))

    def send(self, endpoint=ENDPOINT):
        with net.connection(endpoint, timeout=30) as client:
            return client.post(endpoint, headers={"Authorization": "Bearer sample-secret"}, json={"x": 1})

    def test_two_requests_share_one_warm_connection_without_leaking_credentials(self):
        self.send()
        self.send()
        self.assertEqual(self.factory.call_count, 1)
        self.assertEqual([r.url.path for _, r in self.calls], ["/", "/v1/chat/completions", "/v1/chat/completions"])
        preflight = self.calls[0][1]
        self.assertNotIn("authorization", preflight.headers)
        self.assertNotIn("referer", preflight.headers)
        self.assertFalse(preflight.url.query)
        self.recover.assert_not_called()

    def test_proxy_failure_can_use_active_tun_for_this_target_only(self):
        def handle(request, proxy):
            if proxy:
                raise httpx.ConnectError("reset")
            return httpx.Response(404 if request.url.path == "/" else 200)

        self.handler = handle
        self.assertEqual(self.send().status_code, 200)
        self.send()
        self.assertEqual([p for p, _ in self.calls], ["http://127.0.0.1:8000", None, None, None])
        self.recover.assert_not_called()

    def test_no_automatic_bare_direct_or_manual_proxy_bypass(self):
        for mode, tun in (("auto", False), ("manual", True), ("tun", True)):
            with self.subTest(mode=mode, tun=tun):
                net.clear()
                self.calls.clear()
                net.config.PROXY_MODE = mode
                self.tun.return_value = tun
                self.handler = Mock(side_effect=httpx.ConnectError("sample-secret"))
                with self.assertRaises(net.TargetConnectError) as caught:
                    self.send()
                self.assertNotIn("sample-secret", str(caught.exception))
                self.assertEqual(len(self.calls), 1)
                self.assertIsNotNone(self.calls[0][0])

    def test_paid_post_connect_failure_changes_next_attempt_not_current_attempt(self):
        def handle(request, proxy):
            if request.method == "POST" and proxy:
                raise httpx.ConnectError("TLS reset")
            return httpx.Response(200)

        self.handler = handle
        with self.assertRaises(net.TargetConnectError):
            self.send()
        self.assertEqual(len([r for _, r in self.calls if r.method == "POST"]), 1)
        self.send()
        self.assertEqual([p for p, r in self.calls if r.method == "POST"], ["http://127.0.0.1:8000", None])
        self.assertTrue(self.clients[0].is_closed)

    def test_uncertain_paid_transfer_is_never_replayed(self):
        for error in (httpx.ReadTimeout, httpx.ReadError, httpx.WriteError,
                      httpx.WriteTimeout, httpx.RemoteProtocolError):
            with self.subTest(error=error):
                net.clear()
                self.calls.clear()

                def handle(request, proxy):
                    if request.method == "POST":
                        raise error("sample-secret")
                    return httpx.Response(200)

                self.handler = handle
                with self.assertRaises(error):
                    self.send()
                self.assertEqual(len(self.calls), 2)
                self.assertTrue(self.clients[-1].is_closed)

    def test_auth_denials_and_rate_limits_are_not_route_failures(self):
        for status in (401, 402, 403, 429, 503):
            with self.subTest(status=status):
                net.clear()
                self.calls.clear()
                self.handler = lambda request, proxy: httpx.Response(status)
                result = self.send()
                self.assertEqual(result.status_code, status)
                self.assertEqual(len(self.calls), 2)
                self.recover.assert_not_called()

    def test_proxy_denial_or_bad_certificate_does_not_switch_route(self):
        for error in (httpx.ConnectError("CERTIFICATE_VERIFY_FAILED"),
                      httpx.ProxyError("407 Proxy Authentication Required"),
                      httpx.ProxyError("403 Forbidden"), httpx.ProxyError("401 Unauthorized"),
                      httpx.ProxyError("429 Too Many Requests"), httpx.ProxyError("503 Unavailable")):
            with self.subTest(error=error):
                net.clear()
                self.calls.clear()
                self.handler = Mock(side_effect=error)
                with self.assertRaises(type(error)):
                    self.send()
                self.assertEqual(len(self.calls), 1)

    def test_cancel_after_warmup_prevents_paid_post(self):
        def handle(request, proxy):
            self.ready.return_value = False
            return httpx.Response(200)

        self.handler = handle
        with self.assertRaises(net.TargetConnectError):
            self.send()
        self.assertEqual([r.method for _, r in self.calls], ["HEAD"])
        self.assertTrue(all(c.is_closed for c in self.clients))

    def test_tun_disappearing_blocks_reuse_before_paid_post(self):
        self.handler = lambda request, proxy: (_ for _ in ()).throw(httpx.ConnectError("reset")) if proxy else httpx.Response(200)
        self.send()
        self.tun.return_value = False
        count = len(self.calls)
        with self.assertRaises(net.TargetConnectError):
            self.send()
        self.assertEqual(len(self.calls), count)
        self.assertTrue(self.clients[-1].is_closed)

    def test_network_generation_discards_old_pool(self):
        self.send()
        self.version.return_value = 8
        self.send()
        self.assertEqual(self.factory.call_count, 2)
        self.assertTrue(self.clients[0].is_closed)

    def test_warm_hint_during_network_loss_does_not_skip_formal_wait(self):
        self.send()
        with patch.object(net.proxy_runtime, "url", side_effect=httpx.ConnectError("offline")):
            self.assertFalse(net.warm_available(smarty._SMARTY_URL))
            self.ready.return_value = False
            with patch.object(smarty, "_smarty_query_via_curl") as curl:
                with self.assertRaises(httpx.ConnectError):
                    smarty._smarty_query("Example")
                curl.assert_not_called()
            self.ready.assert_called()

    def test_expired_connections_are_warmed_again(self):
        with patch.object(net.time, "monotonic", return_value=100):
            self.send()
        with patch.object(net.time, "monotonic", return_value=146):
            self.send()
        self.assertEqual(self.factory.call_count, 2)
        self.assertTrue(self.clients[0].is_closed)

    def test_threads_do_not_close_each_others_sessions(self):
        self.send()
        first = self.clients[0]
        errors = []

        def work():
            try:
                self.send()
                net.clear()
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=work)
        thread.start()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertFalse(first.is_closed)
        self.assertTrue(self.clients[1].is_closed)

    def test_no_redirect_and_no_embedded_url_credentials(self):
        self.handler = lambda request, proxy: httpx.Response(302, headers={"Location": "https://other.invalid/"})
        self.send()
        self.assertTrue(all(r.url.host == "provider.invalid" for _, r in self.calls))
        with self.assertRaises(ValueError):
            self.send("https://user:sample-secret@provider.invalid/v1")

    def test_smarty_warmup_has_no_address_or_key_and_paid_get_has_both(self):
        self.handler = lambda request, proxy: httpx.Response(200, json=[{"analysis": {"dpv_match_code": "Y"}}])
        result = smarty._smarty_warm_query({"street": "Example", "auth-id": "sample-id", "auth-token": "sample-secret"})
        self.assertEqual(result["analysis"]["dpv_match_code"], "Y")
        self.assertFalse(self.calls[0][1].url.query)
        self.assertEqual(self.calls[1][1].url.params["auth-token"], "sample-secret")

    def test_actual_model_path_uses_warm_connection_for_successive_calls(self):
        self.handler = lambda request, proxy: httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        with patch.object(ai.config, "DEEPSEEK_BASE_URL", "https://provider.invalid/v1"):
            self.assertEqual(ai._chat_content([], 100), "ok")
            self.assertEqual(ai._chat_content([], 100), "ok")
        self.assertEqual(self.factory.call_count, 1)
        self.assertEqual(len([r for _, r in self.calls if r.method == "POST"]), 2)

    def test_smarty_local_cancel_during_warmup_prevents_paid_get(self):
        from server.smarty_retry import current_policy
        policy = Mock()

        def handle(request, proxy):
            policy.check_stop.side_effect = InterruptedError("cancelled")
            return httpx.Response(200)

        self.handler = handle
        token = current_policy.set(policy)
        try:
            with self.assertRaises(InterruptedError):
                smarty._smarty_warm_query({"auth-token": "sample-secret"})
        finally:
            current_policy.reset(token)
        self.assertEqual([r.method for _, r in self.calls], ["HEAD"])

    def test_smarty_http_denials_strip_credentials_and_preserve_retry_after(self):
        self.handler = lambda request, proxy: httpx.Response(429, headers={"Retry-After": "7"})
        with self.assertRaises(httpx.HTTPStatusError) as caught:
            smarty._smarty_warm_query({"auth-token": "sample-secret", "street": "Example"})
        self.assertFalse(caught.exception.request.url.query)
        self.assertEqual(caught.exception.response.headers["Retry-After"], "7")
        self.assertNotIn("sample-secret", str(caught.exception))

    def test_warmup_transfer_failure_is_safe_but_contains_no_paid_request(self):
        for error in (httpx.ReadTimeout, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError):
            with self.subTest(error=error):
                net.clear()
                self.calls.clear()
                self.handler = Mock(side_effect=error("sample-secret"))
                with self.assertRaises(net.TargetConnectError) as caught:
                    self.send()
                self.assertNotIn("sample-secret", str(caught.exception))
                self.assertTrue(all(r.method == "HEAD" for _, r in self.calls))
                self.assertEqual(len(self.calls), 2)

    def test_next_smarty_query_reuses_successful_warm_route(self):
        self.handler = lambda request, proxy: httpx.Response(200, json=[{"analysis": {"dpv_match_code": "Y"}}])
        with patch.object(smarty, "_CURL", "curl"), patch.object(smarty, "_smarty_query_via_curl") as curl:
            curl.side_effect = smarty._CurlConnectError("TLS failed before send")
            self.assertEqual(smarty._smarty_query("Example")["analysis"]["dpv_match_code"], "Y")
            self.assertEqual(smarty._smarty_query("Example 2")["analysis"]["dpv_match_code"], "Y")
        curl.assert_called_once()
        self.assertEqual(self.factory.call_count, 1)
        self.assertEqual(len(self.calls), 3)
        self.recover.assert_not_called()

    def test_deepseek_direct_bypasses_system_proxy_even_when_proxy_configured(self):
        self.handler = lambda request, proxy: httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        for mode in ("manual", "auto"):
            with self.subTest(mode=mode):
                net.clear()
                self.calls.clear()
                self.factory.reset_mock()
                net.config.PROXY_MODE = mode
                with patch.object(ai.config, "DEEPSEEK_BASE_URL", "https://provider.invalid/v1"), \
                        patch.object(ai.config, "DEEPSEEK_DIRECT", True):
                    self.assertEqual(ai._chat_content([], 100), "ok")
                    self.assertEqual(ai._chat_content([], 100), "ok")
                self.assertEqual(self.factory.call_count, 1)
                self.assertIsNone(self.factory.call_args.kwargs["proxy"])
                self.assertIs(self.factory.call_args.kwargs["trust_env"], False)
                self.assertTrue(all(proxy is None for proxy, _ in self.calls))

    def test_deepseek_direct_false_still_uses_proxy(self):
        self.handler = lambda request, proxy: httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        with patch.object(ai.config, "DEEPSEEK_BASE_URL", "https://provider.invalid/v1"), \
                patch.object(ai.config, "DEEPSEEK_DIRECT", False):
            self.assertEqual(ai._chat_content([], 100), "ok")
        self.assertEqual(self.factory.call_args.kwargs["proxy"], "http://127.0.0.1:8000")
        self.assertTrue(all(proxy == "http://127.0.0.1:8000" for proxy, _ in self.calls))

    def test_direct_connection_still_respects_cancel_before_post(self):
        def handle(request, proxy):
            self.ready.return_value = False
            return httpx.Response(200)

        self.handler = handle
        with self.assertRaises(net.TargetConnectError):
            with net.connection(ENDPOINT, timeout=30, direct=True) as client:
                client.post(ENDPOINT, json={"x": 1})
        self.assertEqual([r.method for _, r in self.calls], ["HEAD"])
        self.assertIsNone(self.calls[0][0])
        self.assertTrue(all(c.is_closed for c in self.clients))
