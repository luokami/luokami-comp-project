"""Controlled negative-cache refresh: temporary SQLite and mocked transport only."""
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx

import tests  # Isolate config before store's import-time init_db.
from server import config, smarty_retry, store
from server.steps import smarty


ADDRESS = "123 Example St Ste 200, Birmingham, AL 35203"
STANDARD = "123 Example St Ste 200, Birmingham AL 35203"


def candidate(dpv="Y"):
    return {"analysis": {"dpv_match_code": dpv}, "delivery_line_1": "123 Example St Ste 200",
            "components": {"city_name": "Birmingham", "state_abbreviation": "AL", "zipcode": "35203"}}


def http_error(code, delay=""):
    request = httpx.Request("GET", "https://example.invalid/")
    response = httpx.Response(code, request=request, headers={"Retry-After": delay})
    return httpx.HTTPStatusError("offline status", request=request, response=response)


class SmartyNegativeRefreshTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DB_PATH=root / "test.db", SHOTS_DIR=root / "shots",
                                        SMARTY_AUTH_ID="offline", SMARTY_AUTH_TOKEN="offline",
                                        SMARTY_DAILY_LIMIT=20))
        store.init_db()
        for target in ("socket.socket.connect", "socket.create_connection", "subprocess.Popen"):
            blocked = self.enterContext(patch(target, side_effect=AssertionError("real network/process")))
            self.addCleanup(blocked.assert_not_called)  # Detect attempted I/O even if the caller catches it.
        self.enterContext(patch.object(smarty, "_CURL", "offline-curl"))
        self.enterContext(patch.object(smarty.provider_http, "warm_available", return_value=False))
        warm = self.enterContext(patch.object(smarty, "_smarty_warm_query", side_effect=AssertionError("unexpected warm query")))
        self.addCleanup(warm.assert_not_called)
        self.query = self.enterContext(patch.object(smarty, "_smarty_query_via_curl", return_value=candidate()))
        self.card = self.enterContext(patch.object(smarty, "_result_card", return_value="offline-card"))
        self.enterContext(patch.object(smarty_retry.proxy_runtime, "wait_ready", return_value=True))
        self.recover = self.enterContext(patch.object(smarty_retry.proxy_runtime, "recover", return_value=True))
        self.sleep = self.enterContext(patch.object(smarty_retry.time, "sleep"))
        self.key = store.smarty_cache_key(ADDRESS)
        self.assertTrue(self.key.startswith("address-v2|zip:35203|"))

    def seed(self, status="fail", standard=""):
        store.smarty_cache_put(self.key, status, standard)
        return self.cache_row()

    def cache_row(self):
        with closing(store._con()) as connection:
            return dict(connection.execute("SELECT * FROM smarty_cache WHERE address_norm=?", (self.key,)).fetchone())

    def check(self, **kwargs):
        return smarty_retry.verify_address(ADDRESS, verify=lambda address, **kw: smarty.verify_address(
            address, refresh_negative_cache=True, **kw), **kwargs)

    def test_default_negative_cache_still_costs_nothing(self):
        for status in ("fail", "missing"):
            with self.subTest(status=status):
                before = self.seed(status)
                result = smarty.verify_address(ADDRESS)
                self.assertEqual(result["status"], "fail")
                self.assertIn("缓存", result["message"])
                self.assertEqual(self.cache_row(), before)
        self.query.assert_not_called()
        self.assertEqual(store.quota_today(), 0)

    def test_v2_negative_cache_refreshes_through_real_counted_query(self):
        for status in ("fail", "missing"):
            with self.subTest(status=status):
                self.seed(status)
                self.query.reset_mock()
                used = store.quota_today()
                result = self.check()
                self.assertEqual(result["status"], "pass")
                self.assertEqual(result["standard_address"], STANDARD)
                self.assertEqual(result["smarty_retry"]["attempts"], 1)
                self.assertEqual(result["smarty_retry"]["kind"], "verified")
                self.query.assert_called_once()
                self.assertEqual(store.quota_today(), used + 1)
                self.assertEqual(store.smarty_cache_get(self.key)["status"], "pass")

    def test_valid_pass_and_warnings_are_reused_even_with_refresh(self):
        for warnings in ([], ["CMRA", "投递提示"]):
            status = "pass|" + json.dumps(warnings) if warnings else "pass"
            before = self.seed(status, STANDARD)
            result = self.check()
            self.assertEqual(result["status"], "pass")
            self.assertEqual(result["warnings"], warnings)
            self.assertEqual(result["smarty_retry"]["attempts"], 0)
            self.assertEqual(self.cache_row(), before)
        self.query.assert_not_called()
        self.assertEqual(store.quota_today(), 0)

    def test_invalid_pass_cache_does_not_become_trusted_with_refresh(self):
        for status, standard in (("pass", ""), ("pass", STANDARD.replace("35203", "35204")),
                                 ("pass|not-json", STANDARD)):
            with self.subTest(status=status, standard=standard):
                self.seed(status, standard)
                self.query.reset_mock()
                self.assertEqual(self.check()["status"], "pass")
                self.query.assert_called_once()

    def test_definitive_fresh_negative_is_not_the_old_cached_rejection(self):
        for payload, expected in (({}, "fail"), (candidate("D"), "missing")):
            self.seed("fail")
            self.query.return_value = payload
            used = store.quota_today()
            result = self.check()
            self.assertEqual(result["status"], "fail")
            self.assertEqual(result["smarty_retry"]["attempts"], 1)
            self.assertNotIn("缓存", result["message"])
            self.assertEqual(store.quota_today(), used + 1)
            self.assertEqual(store.smarty_cache_get(self.key)["status"], expected)

    def test_unknown_delivery_never_replays_or_replaces_negative_cache(self):
        for error in (httpx.ReadTimeout("offline"), httpx.WriteError("offline"), httpx.TransportError("offline")):
            with self.subTest(error=type(error).__name__):
                before = self.seed("missing")
                self.query.reset_mock()
                self.query.side_effect = error
                result = self.check()
                self.assertEqual(result["status"], "suspect")
                self.assertEqual(result["smarty_retry"]["kind"], "uncertain_delivery")
                self.assertEqual(result["smarty_retry"]["attempts"], 1)
                self.assertFalse(result["smarty_retry"]["retryable"])
                self.query.assert_called_once()
                self.assertEqual(self.cache_row(), before)
        self.recover.assert_not_called()
        self.card.assert_not_called()
        self.assertEqual(store.quota_today(), 0)  # Local counter is not a provider bill.

    def test_missing_credentials_do_not_delete_negative_cache_or_send(self):
        before = self.seed()
        with patch.object(config, "SMARTY_AUTH_TOKEN", ""):
            result = self.check()
        self.assertEqual(result["status"], "suspect")
        self.assertEqual(result["smarty_retry"]["kind"], "auth")
        self.assertEqual(result["smarty_retry"]["attempts"], 0)
        self.query.assert_not_called()
        self.assertEqual(self.cache_row(), before)

    def test_unverifiable_success_does_not_overwrite_negative_cache(self):
        for payload in ({"analysis": {}, "components": {}},
                        {"analysis": {"dpv_match_code": "Y"}, "components": {}}):
            before = self.seed("missing")
            self.query.return_value = payload
            result = self.check()
            self.assertEqual(result["status"], "suspect")
            self.assertEqual(self.cache_row(), before)
            self.assertEqual(result["smarty_retry"]["attempts"], 1)
        self.card.assert_not_called()

    def test_auth_quota_service_and_long_rate_limit_never_overwrite_cache(self):
        for code, delay, kind in ((401, "", "auth"), (403, "", "auth"), (402, "", "quota"),
                                   (503, "", "service"), (429, "120", "rate_limit"), (429, "", "rate_limit")):
            with self.subTest(code=code, delay=delay):
                before = self.seed()
                self.query.reset_mock()
                self.query.side_effect = http_error(code, delay)
                result = self.check()
                self.assertEqual(result["status"], "quota" if code == 402 else "suspect")
                self.assertEqual(result["smarty_retry"]["kind"], kind)
                self.query.assert_called_once()
                self.assertEqual(self.cache_row(), before)
        self.sleep.assert_not_called()
        self.recover.assert_not_called()
        self.assertEqual(store.quota_today(), 0)

    def test_short_rate_limit_still_uses_existing_retry_budget(self):
        self.seed()
        self.query.side_effect = [http_error(429, "2"), candidate()]
        result = self.check()
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["smarty_retry"]["attempts"], 2)
        self.assertEqual(result["smarty_retry"]["history"], [{"kind": "rate_limit", "delay_s": 2}])
        self.assertEqual(self.query.call_count, 2)
        self.assertEqual(store.quota_today(), 1)
        self.recover.assert_not_called()

    def test_known_unsent_connection_failures_remain_capped_at_three(self):
        before = self.seed()
        self.query.side_effect = httpx.ConnectError("offline")
        result = self.check()
        self.assertEqual(result["status"], "suspect")
        self.assertEqual(result["smarty_retry"]["kind"], "network")
        self.assertEqual(result["smarty_retry"]["attempts"], 3)
        self.assertEqual(self.query.call_count, 3)
        self.assertEqual(self.cache_row(), before)
        self.assertEqual(store.quota_today(), 0)

    def test_local_quota_exhaustion_prevents_transport_and_keeps_cache(self):
        before = self.seed()
        with patch.object(config, "SMARTY_DAILY_LIMIT", 0):
            result = self.check()
        self.assertEqual(result["status"], "quota")
        self.assertEqual(result["smarty_retry"]["attempts"], 0)
        self.query.assert_not_called()
        self.assertEqual(self.cache_row(), before)

    def test_quota_exhausted_during_backoff_prevents_next_send(self):
        before = self.seed()
        self.query.side_effect = http_error(429, "2")
        with patch.object(store, "quota_today", side_effect=[0, 20]):
            result = self.check()
        self.assertEqual(result["status"], "quota")
        self.query.assert_called_once()
        self.assertEqual(self.cache_row(), before)

    def test_stop_before_or_during_backoff_preserves_negative_cache(self):
        before = self.seed()
        result = self.check(stopped=lambda: True)
        self.assertEqual(result["smarty_retry"]["kind"], "stopped")
        self.query.assert_not_called()
        self.query.side_effect = httpx.ConnectError("offline")
        result = self.check(stopped=lambda: self.sleep.called)
        self.assertEqual(result["smarty_retry"]["kind"], "stopped")
        self.query.assert_called_once()
        self.assertEqual(self.cache_row(), before)
        self.assertEqual(store.quota_today(), 0)
