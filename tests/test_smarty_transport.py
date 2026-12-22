"""Smarty curl 传输边界，离线模拟，不连接外部服务。"""
import subprocess
import unittest
from unittest.mock import patch

import httpx
import tests
from server import proxy_runtime
from server.steps import smarty


def response(code, output):
    return subprocess.CompletedProcess([], code, stdout=output, stderr=b"private-stderr sample-token")


class SmartyTransportTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(smarty, "_CURL", "curl"))
        self.enterContext(patch.multiple(smarty.config, SMARTY_AUTH_ID="sample-id",
                                         SMARTY_AUTH_TOKEN="sample-token", SMARTY_DAILY_LIMIT=10))
        self.enterContext(patch.object(proxy_runtime, "wait_ready", return_value=True))
        self.enterContext(patch.object(proxy_runtime, "url", return_value=""))
        self.recover = self.enterContext(patch.object(proxy_runtime, "recover", return_value=True))
        self.run = self.enterContext(patch.object(subprocess, "run"))
        self.warm = self.enterContext(patch.object(smarty, "_smarty_warm_query",
                                    side_effect=smarty.provider_http.TargetConnectError("连接未建立")))
        self.enterContext(patch.object(smarty.time, "sleep"))

    def test_tls_reset_before_send_recovers_once(self):
        self.run.return_value = response(35, b"\n000|0|0.000000")
        self.warm.side_effect = None
        self.warm.return_value = {"ok": True}
        self.assertEqual(smarty._smarty_query("Example"), {"ok": True})
        self.run.assert_called_once()
        self.warm.assert_called_once()
        self.recover.assert_not_called()
        self.assertIn("\n%{http_code}|%{size_request}|%{time_appconnect}", self.run.call_args.args[0])

    def test_repeated_tls_failure_does_not_loop(self):
        self.run.return_value = response(35, b"\r\n000|0|0")
        with self.assertRaisesRegex(httpx.ConnectError, "连接未建立"):
            smarty._smarty_query("Example")
        self.run.assert_called_once()
        self.assertEqual(self.warm.call_count, 2)
        self.recover.assert_not_called()

    def test_ambiguous_or_other_errors_never_replay(self):
        for code, output in (
            (35, b"\n000"), (35, b""), (35, b"\n000||0"), (35, b"\n000|0|"),
            (35, b"\n000|9|0"), (35, b"\n000|0|0.000001"), (35, b"\n401|0|0"),
            (35, b"body\n000|0|0"), (35, b"\n000|0|0sample-token"),
            (28, b"\n000|0|0"), (56, b"\n000|0|0"),
        ):
            with self.subTest(code=code, output=output):
                self.run.reset_mock()
                self.run.return_value = response(code, output)
                with self.assertRaises(httpx.TransportError) as caught:
                    smarty._smarty_query("Example")
                self.assertNotIsInstance(caught.exception, httpx.ConnectError)
                self.assertIn(f"curl {code}", str(caught.exception))
                self.run.assert_called_once()
                self.recover.assert_not_called()

    def test_sanitized_diagnostics_for_both_entry_points(self):
        with patch.object(smarty, "_cached_address", return_value=None), \
                patch.object(smarty.store, "quota_today", return_value=0), \
                patch.object(smarty.store, "quota_incr") as charged, \
                patch.object(smarty.store, "smarty_cache_put") as cached:
            for fn in (smarty.verify_address, smarty.standardize_address):
                for code, text, expected in ((35, b"\n000|0|0.000000", "TargetConnectError"),
                                             (56, b"\n000|99|1", "状态未确认")):
                    self.run.return_value = response(code, text)
                    result = fn("Example")
                    self.assertEqual(result["status"], "suspect")
                    if code != 35:
                        self.assertIn(f"curl {code}", result["message"])
                    self.assertIn(expected, result["message"])
                    for private in ("sample-id", "sample-token", "private-stderr", "https://", "Example"):
                        self.assertNotIn(private, result["message"])
            charged.assert_not_called()
            cached.assert_not_called()

    def test_http_failure_has_no_sensitive_request_url(self):
        self.run.return_value = response(0, b"[]\n401|132|0.1")
        with self.assertRaises(httpx.HTTPStatusError) as caught:
            smarty._smarty_query("Example")
        self.assertEqual(caught.exception.response.status_code, 401)
        self.assertFalse(caught.exception.request.url.query)
        self.recover.assert_not_called()
