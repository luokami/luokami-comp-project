"""离线模拟 Smarty 核验，避免使用真实额度、浏览器和本地业务库。"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import Mock, patch

import httpx

import tests
from server import smarty_retry as retry
from server.steps import smarty


def http_error(code, delay=""):
    req = httpx.Request("GET", "https://example.invalid/?token=sample-secret")
    res = httpx.Response(code, request=req, headers={"Retry-After": delay})
    return httpx.HTTPStatusError("sample-secret", request=req, response=res)


class SmartyRetryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.multiple(smarty.config, SMARTY_AUTH_ID="sample",
                                         SMARTY_AUTH_TOKEN="sample-secret", SMARTY_DAILY_LIMIT=9))
        self.enterContext(patch.object(smarty, "_CURL", "curl"))
        self.real_curl = smarty._smarty_query_via_curl
        self.enterContext(patch.object(retry.proxy_runtime, "url", return_value=""))
        self.query = self.enterContext(patch.object(smarty, "_smarty_query_via_curl"))
        self.cached = self.enterContext(patch.object(smarty, "_cached_address", return_value=None))
        self.enterContext(patch.object(smarty, "_result_card", return_value=""))
        self.quota = self.enterContext(patch.object(smarty.store, "quota_today", return_value=0))
        self.charged = self.enterContext(patch.object(smarty.store, "quota_incr"))
        self.put = self.enterContext(patch.object(smarty.store, "smarty_cache_put"))
        self.enterContext(patch.object(retry.proxy_runtime, "wait_ready", return_value=True))
        self.recover = self.enterContext(patch.object(retry.proxy_runtime, "recover", return_value=True))
        self.sleep = self.enterContext(patch.object(retry.time, "sleep"))
        self.log = Mock()

    def check(self, **kw):
        result = retry.verify_address("Example", tag="r1", emit=self.log, **kw)
        self.assertNotIn("sample-secret", json.dumps(result) + str(self.log.call_args_list))
        self.assertIsNone(retry.current_policy.get())
        return result

    def test_preconnect_recovery_and_quota_count(self):
        self.query.side_effect = [httpx.ConnectError("sample-secret"), httpx.ConnectTimeout("sample-secret"),
                                  {"analysis": {"dpv_match_code": "Y"}, "delivery_line_1": "123 Example St",
                                   "components": {"city_name": "Birmingham", "state_abbreviation": "AL", "zipcode": "35203"}}]
        result = self.check()
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["smarty_retry"]["retries"], 2)
        self.assertEqual([x["delay_s"] for x in result["smarty_retry"]["history"]], [2, 4])
        self.assertEqual(self.recover.call_count, 2)
        self.charged.assert_called_once()

    def test_capped_network_failure_is_resumable(self):
        self.query.side_effect = httpx.ConnectError("sample-secret")
        result = self.check()
        self.assertEqual(result["status"], "suspect")
        self.assertEqual(result["smarty_retry"]["kind"], "network")
        self.assertTrue(result["smarty_retry"]["retryable"])
        self.assertEqual(self.query.call_count, 3)
        self.assertEqual(self.recover.call_count, 2)
        self.charged.assert_not_called()
        self.put.assert_not_called()

    def test_target_failure_stays_within_budget_without_global_recovery(self):
        self.query.side_effect = smarty._CurlConnectError("connection failed")
        self.enterContext(patch.object(smarty, "_smarty_warm_query",
            side_effect=smarty.provider_http.TargetConnectError("connection failed")))
        info = self.check()["smarty_retry"]
        self.assertEqual(info["attempts"], 3)
        self.assertTrue(info["retryable"])
        self.recover.assert_not_called()

    def test_certificate_and_proxy_denial_are_not_resumed_next_round(self):
        for error in (httpx.ConnectError("CERTIFICATE_VERIFY_FAILED sample-secret"),
                      httpx.ProxyError("401 sample-secret"), httpx.ProxyError("407 sample-secret")):
            with self.subTest(error=error):
                self.query.reset_mock()
                self.query.side_effect = error
                info = self.check()["smarty_retry"]
                self.assertFalse(info["retryable"])
                self.query.assert_called_once()
                self.recover.assert_not_called()

    def test_rejected_requests_obey_retry_after(self):
        self.query.side_effect = [http_error(429, "6"), http_error(429, "120")]
        info = self.check()["smarty_retry"]
        self.assertEqual(info["history"], [{"kind": "rate_limit", "delay_s": 6}])
        self.assertEqual(info["retry_after_s"], 120)
        self.assertEqual(self.query.call_count, 2)
        self.assertTrue(info["retryable"])
        self.recover.assert_not_called()
        self.put.assert_not_called()

    def test_no_replay_for_unknown_delivery_auth_and_service_failure(self):
        for exc, kind in [(httpx.ReadTimeout("sample-secret"), "uncertain_delivery"),
                          (httpx.TransportError("sample-secret"), "uncertain_delivery"),
                          (httpx.WriteError("sample-secret"), "uncertain_delivery"),
                          (http_error(401), "auth"), (http_error(402), "quota"),
                          (http_error(403), "auth"), (http_error(503), "service")]:
            with self.subTest(kind=kind):
                self.query.reset_mock()
                self.query.side_effect = exc
                r = self.check()
                self.assertEqual(r["smarty_retry"]["kind"], kind)
                self.assertFalse(r["smarty_retry"]["retryable"])
                self.assertEqual(r["status"], "quota" if kind == "quota" else "suspect")
                self.query.assert_called_once()
        self.put.assert_not_called()
        self.charged.assert_not_called()

    def test_stopping_before_and_during_backoff(self):
        self.assertEqual(self.check(stopped=lambda: True)["smarty_retry"]["kind"], "stopped")
        self.query.assert_not_called()
        self.query.side_effect = httpx.ConnectError("sample-secret")
        r = self.check(stopped=lambda: self.sleep.called)
        self.assertEqual(r["smarty_retry"]["kind"], "stopped")
        self.assertFalse(r["smarty_retry"]["retryable"])
        self.query.assert_called_once()
        self.recover.assert_not_called()

    def test_budget_exhausted_during_wait(self):
        self.query.side_effect = http_error(429, "2")
        self.quota.side_effect = [0, 9]
        self.assertEqual(self.check()["status"], "quota")
        self.query.assert_called_once()
        self.put.assert_not_called()

    def test_cache_or_missing_configuration_cost_nothing(self):
        self.cached.return_value = {"status": "missing", "standard": ""}
        self.assertEqual(self.check()["smarty_retry"]["kind"], "missing_suite")
        self.cached.return_value = None
        with patch.object(smarty.config, "SMARTY_AUTH_ID", ""):
            self.assertEqual(self.check()["smarty_retry"]["kind"], "auth")
        self.query.assert_not_called()
        self.charged.assert_not_called()

    def test_malformed_success_is_not_an_invalid_address(self):
        for payload in (None, {}, [{}], [None], "bad"):
            with self.assertRaises(ValueError):
                smarty._candidate(payload)
        self.query.return_value = {"analysis": {}}
        self.assertEqual(self.check()["status"], "suspect")
        self.put.assert_not_called()
        self.query.return_value = smarty._candidate([])
        r = self.check()
        self.assertEqual(r["status"], "fail")
        self.assertEqual(r["smarty_retry"]["kind"], "invalid")
        self.assertFalse(r["smarty_retry"]["retryable"])

    def test_unstructured_adapter_never_replays(self):
        mock = Mock(return_value={"status": "suspect", "message": "TransportError"})
        self.assertFalse(self.check(verify=mock)["smarty_retry"]["retryable"])
        mock.assert_called_once_with("Example", tag="r1")

    def test_curl_honors_only_final_retry_after_and_missing_header_never_replays(self):
        for header, delay in ((b"Retry-After: 120\r\n", 120), (b"", 0), (b"Retry-After: bad\r\n", 0)):
            with self.subTest(header=header), patch.object(smarty.subprocess, "run") as curl:
                curl.return_value = Mock(returncode=0, stdout=(
                    b"HTTP/1.1 200 Connection established\r\nRetry-After: 2\r\n\r\n"
                    b"HTTP/2 429\r\n" + header + b"X-Test: sample-secret\r\n\r\n[]\n429|123|0.1"))
                self.query.side_effect = self.real_curl
                info = self.check()["smarty_retry"]
                self.assertEqual(info["kind"], "rate_limit")
                self.assertEqual(info["retry_after_s"], delay)
                self.assertEqual(info["retryable"], bool(delay))
                curl.assert_called_once()

    def test_one_remaining_slot_reserved_across_verify_and_standardize(self):
        entered = threading.Event()
        proceed = threading.Event()
        waiting = threading.Event()
        def query(_):
            entered.set()
            self.assertTrue(proceed.wait(3))
            return {"analysis": {"dpv_match_code": "Y"}, "delivery_line_1": "123 Example St",
                    "components": {"city_name": "Birmingham", "state_abbreviation": "AL", "zipcode": "35203"}}

        def count():
            if entered.is_set():
                waiting.set()
            return 8 + self.charged.call_count

        self.query.side_effect = query
        self.quota.side_effect = count
        with ThreadPoolExecutor(max_workers=2) as pool:
            job = pool.submit(self.check)
            self.assertTrue(entered.wait(3))
            other = pool.submit(smarty.standardize_address, "Other")
            try:
                self.assertTrue(waiting.wait(3))
                self.assertFalse(other.done())
            finally:
                proceed.set()
            self.assertEqual(job.result()["status"], "pass")
            self.assertEqual(other.result()["status"], "quota")
        self.query.assert_called_once()
        self.charged.assert_called_once()
        self.assertEqual(smarty._reserved, 0)
