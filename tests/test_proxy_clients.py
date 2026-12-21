"""模拟本机代理切换，确保测试不访问外部网站或使用真实密钥。"""
import subprocess
import unittest
from unittest.mock import Mock, patch

import httpx
import tests
from server import deepseek_client, email_enrich, proxy_runtime
from server.steps import contact_quality, smarty, streetview


class ProxyClientTests(unittest.TestCase):
    def setUp(self):
        self.url = self.enterContext(patch.object(proxy_runtime, "url", return_value=""))
        self.ready = self.enterContext(patch.object(proxy_runtime, "wait_ready", return_value=True))
        self.version = self.enterContext(patch.object(proxy_runtime, "generation", return_value=5))
        self.recover = self.enterContext(patch.object(proxy_runtime, "recover", return_value=True))
        self.enterContext(patch.multiple(smarty, _smarty_client=None, _smarty_route=None))
        self.enterContext(patch.object(deepseek_client.config, "DEEPSEEK_BASE_URL", "https://model.invalid/v1"))
        deepseek_client.provider_http.clear()
        self.addCleanup(deepseek_client.provider_http.clear)

    def test_tun_ignores_environment_proxy_for_all_clients(self):
        with patch.object(httpx, "Client") as client, patch.object(httpx, "stream") as stream:
            session = client.return_value.__enter__.return_value
            session.get.return_value.json.return_value = {}
            session.post.return_value.status_code = 200
            stream.return_value.__enter__.return_value.status_code = 404
            streetview._geocode("Example")
            smarty.api_mine_suites("Example")
            smarty._probe_client(False, "")
            smarty._smarty_client_get()
            email_enrich._http_get("https://example.invalid/", {})
            email_enrich._http_post("https://example.invalid/", {}, {})
            deepseek_client._post_chat({}, {})
            contact_quality._read_public_profile("https://example.invalid/")
            self.assertEqual(client.call_count, 7)
            stream.assert_called_once()
            for args in [*client.call_args_list, stream.call_args]:
                self.assertIsNone(args.kwargs["proxy"])
                self.assertIs(args.kwargs["trust_env"], False)

    def test_smarty_pool_is_discarded_on_switch_even_if_same_url(self):
        with patch.object(httpx, "Client", side_effect=[Mock(), Mock(), Mock()]) as factory:
            first = smarty._smarty_client_get()
            self.assertIs(first, smarty._smarty_client_get())
            self.version.return_value += 1
            second = smarty._smarty_client_get()
            first.close.assert_called_once()
            self.url.return_value = "http://127.0.0.1:8010"
            smarty._smarty_client_get()
            second.close.assert_called_once()
            self.assertEqual(factory.call_args.kwargs["proxy"], self.url.return_value)

    def test_suite_recovery_reuses_same_anchor_on_new_connection(self):
        old, new = Mock(), Mock()
        old.get.side_effect = httpx.ConnectError("offline")
        new.get.return_value = httpx.Response(200, json=[{"analysis": {"dpv_match_code": "Y"}}])
        self.url.side_effect = ["http://127.0.0.1:8010", ""]
        with patch.object(smarty, "_own_key_ready", return_value=True), \
                patch.object(smarty.store, "mined_get", return_value=None), \
                patch.object(smarty.store, "mined_put") as cache, \
                patch.object(httpx, "Client", side_effect=[old, new]) as client:
            suites = smarty.web_mine_suites("100 Example St", max_suites=1)
            self.assertEqual(suites, ["100 Example St Ste 100"])
            self.assertEqual(old.get.call_args, new.get.call_args)
            self.assertIsNone(client.call_args.kwargs["proxy"])
            old.close.assert_called_once()
            new.close.assert_called_once()
            cache.assert_called_once()

    def test_smarty_http_status_failure_does_not_switch_route(self):
        with patch.object(smarty, "_CURL", "curl"), patch.object(subprocess, "run") as run:
            run.return_value = Mock(returncode=0, stdout=b"[]\n402")
            with self.assertRaises(httpx.HTTPStatusError) as err:
                smarty._smarty_query("Example")
            self.assertEqual(err.exception.response.status_code, 402)
            run.assert_called_once()
            self.recover.assert_not_called()

    def test_curl_retries_before_connect_only_and_reloads_route(self):
        self.url.side_effect = ["http://127.0.0.1:8010", ""]
        with patch.object(smarty, "_CURL", "curl"), patch.object(subprocess, "run") as run, \
                patch.object(smarty, "_smarty_warm_query", return_value={"ok": True}) as warm:
            run.return_value = Mock(returncode=7)
            self.assertEqual(smarty._smarty_query("Example"), {"ok": True})
            self.assertEqual(run.call_count, 1)
            warm.assert_called_once()
            for call, expected in zip(run.call_args_list, ["http://127.0.0.1:8010"]):
                cmd = call.args[0]
                self.assertEqual(cmd[1], "-q")
                self.assertEqual(cmd[cmd.index("--proxy") + 1], expected)
                self.assertEqual(cmd[cmd.index("--noproxy") + 1], "")
            self.recover.assert_not_called()

    def test_curl_never_replays_ambiguous_failure_or_logs_secrets(self):
        with patch.object(smarty, "_CURL", "curl"), patch.object(subprocess, "run") as run:
            for error in (Mock(returncode=28, stderr=b"sample-secret"),
                          Mock(returncode=18, stdout=b"[]\n200"),
                          subprocess.TimeoutExpired(["curl", "sample-secret"], 45)):
                run.reset_mock()
                run.side_effect = [error]
                with self.assertRaises(httpx.TransportError) as caught:
                    smarty._smarty_query("Example")
                self.assertNotIn("sample-secret", str(caught.exception))
                run.assert_called_once()
            self.recover.assert_not_called()

    def test_post_only_retried_when_connection_not_established(self):
        with patch.object(deepseek_client.provider_http, "connection") as client:
            post = client.return_value.__enter__.return_value.post
            self.url.side_effect = ["http://127.0.0.1:8010", "http://127.0.0.1:8011"]
            post.side_effect = [httpx.ConnectError("offline"), httpx.ReadTimeout("uncertain")]
            with self.assertRaises(httpx.ReadTimeout):
                deepseek_client._post_chat({}, {})
            self.assertEqual(post.call_count, 2)
            self.recover.assert_not_called()

    def test_cancelled_requests_do_not_reach_api(self):
        self.ready.return_value = False
        with patch.object(httpx, "Client") as client, patch.object(subprocess, "run") as run:
            self.assertIsNone(email_enrich._http_post("https://example.invalid/", {}, {}))
            with self.assertRaises(httpx.ConnectError):
                smarty._smarty_query("Example")
            client.assert_not_called()
            run.assert_not_called()
