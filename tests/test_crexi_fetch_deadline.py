"""Offline checks for Crexi's in-page request budget and per-thread tab cache."""
import json
from pathlib import Path
import shutil
import subprocess
import threading
import unittest
from unittest.mock import Mock, patch

import tests
import playwright

from server.steps import crexi


class CrexiFetchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(crexi, "_api_tls", threading.local()))
        self.enterContext(patch.object(crexi.browser, "stop_requested", return_value=False))
        self.goto = self.enterContext(patch.object(crexi.browser, "goto_retry", return_value=Mock(status=200)))
        self.new = self.enterContext(patch.object(crexi.browser, "new_page"))
        self.html = crexi._search_candidates_html
        self.fallback = self.enterContext(patch.object(crexi, "_search_candidates_html"))
        self.page = self.new.return_value
        self.page.url = "https://www.crexi.com/"
        self.page.title.return_value = "Crexi"
        self.page.is_closed.return_value = False

    def test_js_aborts_even_if_fetch_or_body_ignores_signal(self):
        driver = Path(playwright.__file__).parent / "driver"
        node = next((p for p in (driver / "node.exe", driver / "node") if p.is_file()), None)
        node = node or shutil.which("node")
        if not node:
            self.skipTest("No bundled or system Node.js runtime")
        # Run the exact page function against an offline fetch stub. An unresolved
        # promise alone does not keep Node alive, so require the completion marker.
        script = "const request = " + crexi._API_FETCH_JS + r"""
        const assert = require('node:assert/strict');
        const hang = () => new Promise(() => {});
        const timers = new Set();
        const start = global.setTimeout, cancel = global.clearTimeout;
        global.setTimeout = (...args) => {
            const id = start(...args);
            timers.add(id);
            return id;
        };
        global.clearTimeout = id => { timers.delete(id); cancel(id); };
        (async () => {
            for (const mode of ['fetch', 'body', 'denied', 'login', 'ok']) {
                let signal;
                global.fetch = async (url, options) => {
                    signal = options.signal;
                    assert.equal(options.method, 'POST');
                    assert.deepEqual(JSON.parse(options.body), {from: 60});
                    if (mode === 'fetch') return hang();
                    return {status: mode === 'denied' ? 403 : 200,
                            url: mode === 'login' ? 'https://example.invalid/login?secret=123'
                                                   : 'https://example.invalid/search?next=/login',
                            headers: new Map([['retry-after', '45']]),
                            text: mode === 'ok' ? async () => 'items' : hang};
                };
                const result = request(['https://example.invalid/', {from: 60}, 25]);
                if (mode === 'fetch' || mode === 'body') {
                    await assert.rejects(result, /Crexi API timeout/);
                    assert.ok(signal.aborted);
                } else {
                    const response = await result;
                    assert.equal(response.status, mode === 'denied' ? 403 : 200);
                    if (mode === 'ok') assert.equal(response.text, 'items');
                    else if (mode === 'login') {
                        assert.equal(response.auth_required, true);
                        assert.ok(!JSON.stringify(response).includes('example.invalid'));
                    }
                    else assert.equal(response.retry_after, '45');
                    assert.equal(signal.aborted, mode !== 'ok');
                }
                assert.equal(timers.size, 0);
            }
            console.log('complete');
        })().catch(e => { console.error(e); process.exitCode = 1; });
        """
        result = subprocess.run([str(node), "-e", script], capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "complete")

    def test_retry_reuses_remaining_time_and_page_payload(self):
        now = 10.0
        def settle(ms):
            nonlocal now
            now += ms / 1000
        self.page.wait_for_timeout.side_effect = settle
        self.page.evaluate.side_effect = [RuntimeError("fetch failed"), {"status": 200, "text": "{}"}]
        with patch.object(crexi.time, "monotonic", side_effect=lambda: now), \
                crexi.browser.read_scope(None, timeout=7):
            result = crexi._api_search(self.page, "Mesa", "AZ", 2, 60)
        self.assertEqual(result["status"], 200)
        first, second = [call.args[1] for call in self.page.evaluate.call_args_list]
        self.assertEqual(first[:2], second[:2])
        self.assertEqual(first[1]["from"], 60)
        self.assertEqual(first[1]["filters"]["address"]["structuredValues"], ["Mesa, AZ"])
        self.assertEqual((first[2], second[2]), (7000, 2000))
        self.assertEqual(self.goto.call_args.kwargs["retries"], 0)
        self.assertEqual(self.goto.call_args.kwargs["wait_until"], "commit")
        self.page.wait_for_load_state.assert_called_once_with("domcontentloaded", timeout=7000)

    def test_api_200_challenge_or_login_cannot_trigger_reload(self):
        challenge = "<!DOCTYPE html><html><title>Just a moment</title><body>Verify you are human</body>"
        for response, flag in [
            ({"text": challenge}, "requires_verification"),
            ({"text": "\ufeff  <HTML lang='en'>Sign in to continue</HTML>"}, "auth_required"),
            ({"text": "", "auth_required": True}, "auth_required"),
        ]:
            with self.subTest(response=response), patch.object(crexi, "_api_page", return_value=self.page):
                self.page.evaluate.reset_mock()
                self.page.evaluate.return_value = {"status": 200, **response}
                result = crexi.search_candidates("Mesa", "AZ", 0, 9000)
                self.assertTrue(result[flag])
                self.assertEqual(result["http_status"], 200)
                self.assertTrue(result["blocked"])
                self.assertFalse(result["retryable"])
                self.page.evaluate.assert_called_once()
        self.goto.assert_not_called()
        self.fallback.assert_not_called()

    def test_api_json_description_or_nonchallenge_html_does_not_trigger_verification(self):
        card = {"address": [{"stateCode": "AZ", "fullAddress": "10 Main St, Mesa, AZ 85201"}],
                "description": "<html>Just a moment. Verify you are human. Sign in to continue.</html>"}
        with patch.object(crexi, "_api_page", return_value=self.page):
            self.page.evaluate.return_value = {"status": 200, "text": json.dumps({"items": [card], "totalCount": 1})}
            result = crexi.search_candidates("Mesa", "AZ", 0, 9000)
            self.assertEqual(result["status"], "pass")
            self.assertEqual(len(result["candidates"]), 1)
            self.page.evaluate.return_value = {"status": 200, "text": "<html>Service unavailable</html>"}
            result = crexi.search_candidates("Mesa", "AZ", 0, 9000)
            self.assertTrue(result["retryable"])
            self.assertFalse(result.get("blocked"))

    def test_exhausted_budget_does_not_reload_or_return_no_results(self):
        with patch.object(crexi, "_api_page", return_value=self.page), \
                crexi.browser.read_scope(None, timeout=0):
            result = crexi.search_candidates("Mesa", "AZ", 0, 9000)
        self.assertEqual(result["status"], "fail")
        self.assertTrue(result["retryable"])
        self.assertFalse(result.get("not_found"))
        self.page.evaluate.assert_not_called()
        self.goto.assert_not_called()
        self.fallback.assert_not_called()

    def test_timeout_and_body_error_are_retryable_for_search_and_cross_lookup(self):
        for error, count in [("Crexi API timeout", 1), ("response body failed", 2)]:
            for search in (lambda: crexi.search_candidates("Mesa", "AZ", 0, 9000),
                           lambda: crexi.lookup_suites_by_address("10 Main St, Mesa, AZ 85201")):
                with self.subTest(error=error, call=search), patch.object(crexi, "_api_page", return_value=self.page):
                    self.page.evaluate.reset_mock()
                    self.page.evaluate.side_effect = RuntimeError(error)
                    result = search()
                    self.assertEqual(result["status"], "fail")
                    self.assertTrue(result["retryable"])
                    self.assertFalse(result.get("blocked") or result.get("not_found"))
                    self.assertEqual(self.page.evaluate.call_count, count)
        self.fallback.assert_not_called()

    def test_http_denial_stops_navigation_and_closes_new_page(self):
        self.goto.return_value = Mock(status=403, headers={"retry-after": "75"})
        result = crexi.search_candidates("Mesa", "AZ", 0, 9000)
        self.assertTrue(result["blocked"])
        self.assertIn("HTTP 403", result["message"])
        self.assertEqual((result["http_status"], result["retry_after"]), (403, "75"))
        self.assertFalse(result.get("retryable"))
        self.assertEqual(self.goto.call_args.kwargs["wait_until"], "commit")
        self.page.wait_for_load_state.assert_not_called()
        self.page.wait_for_timeout.assert_not_called()
        self.page.evaluate.assert_not_called()
        self.page.close.assert_called_once()
        self.fallback.assert_not_called()

    def test_reload_denial_stops_before_dom_and_retains_status(self):
        self.page.evaluate.side_effect = RuntimeError("body closed")
        self.goto.return_value = Mock(status=429, headers={"Retry-After": "45"})
        with patch.object(crexi, "_api_page", return_value=self.page):
            result = crexi.search_candidates("Mesa", "AZ", 0, 9000)
        self.assertEqual((result["http_status"], result["retry_after"]), (429, "45"))
        self.assertTrue(result["blocked"])
        self.page.wait_for_load_state.assert_not_called()
        self.page.evaluate.assert_called_once()
        self.page.close.assert_called_once()
        self.fallback.assert_not_called()

    def test_http_status_is_structured_for_api_html_detail_and_cross_lookup(self):
        date = "Wed, 21 Oct 2015 07:28:00 GMT"
        self.page.evaluate.return_value = {"status": 403, "text": "", "retry_after": date}
        with patch.object(crexi, "_api_page", return_value=self.page):
            api = crexi.search_candidates("Mesa", "AZ", 0, 9000)
            cross = crexi.lookup_suites_by_address("10 Main St, Mesa, AZ 85201")
        self.goto.return_value = Mock(status=403, headers={"retry-after": date})
        html = self.html("Mesa", "AZ", 0, 9000)
        detail = crexi.fetch_broker_info("https://www.crexi.com/lease/properties/42/example")
        for result in (api, cross, html, detail):
            self.assertTrue(result["blocked"])
            self.assertEqual((result["http_status"], result["retry_after"]), (403, date))
        self.assertEqual([call.kwargs["wait_until"] for call in self.goto.call_args_list], ["commit", "commit"])
        self.page.wait_for_load_state.assert_not_called()
        self.page.wait_for_timeout.assert_not_called()
        self.fallback.assert_not_called()

    def test_html_and_detail_wait_for_dom_and_original_settle_only_after_success(self):
        for get_page, wait in [
            (lambda: self.html("Mesa", "AZ", 0, 9000), 2000),
            (lambda: crexi.fetch_broker_info("https://www.crexi.com/lease/properties/42/example"), 800),
        ]:
            with self.subTest(wait=wait):
                self.page.reset_mock()
                self.page.wait_for_timeout.side_effect = TimeoutError("secret while settling")
                result = get_page()
                self.assertEqual(result["status"], "fail")
                self.assertNotIn("secret", str(result))
                self.assertEqual(self.page.wait_for_load_state.call_args.args, ("domcontentloaded",))
                self.page.wait_for_timeout.assert_called_once_with(wait)
                self.page.close.assert_called_once()

    def test_html_and_detail_navigation_exception_cannot_leak_or_become_http_status(self):
        self.goto.side_effect = RuntimeError("CONNECT HTTP 403 https://user:secret@example.invalid/")
        html = self.html("Mesa", "AZ", 0, 9000)
        detail = crexi.fetch_broker_info("https://www.crexi.com/lease/properties/42/example")
        for result in (html, detail):
            self.assertEqual(result["status"], "fail")
            self.assertNotRegex(str(result), r"403|https|secret|example")
            self.assertNotIn("http_status", result)
            self.assertFalse(result.get("blocked"))
        self.page.wait_for_load_state.assert_not_called()
        self.assertEqual(self.page.close.call_count, 2)

    def test_http_challenge_headers_remain_distinct_from_temporary_denials(self):
        self.goto.return_value = Mock(status=403, headers={"cf-mitigated": "challenge"})
        for result in [crexi.search_candidates("Mesa", "AZ", 0, 9000),
                       self.html("Mesa", "AZ", 0, 9000),
                       crexi.fetch_broker_info("https://www.crexi.com/lease/properties/42/example")]:
            self.assertEqual(result["http_status"], 403)
            self.assertTrue(result["requires_verification"])
        self.page.wait_for_load_state.assert_not_called()

    def test_connect_error_and_navigation_text_do_not_forge_http_denial_or_leak_urls(self):
        for reason in ("net::ERR_TUNNEL_CONNECTION_FAILED", "CONNECT failed HTTP 403"):
            with self.subTest(reason=reason), patch.object(crexi.browser, "_tls", threading.local()):
                self.goto.side_effect = RuntimeError(reason + " https://name:secret@example.invalid/")
                result = crexi.search_candidates("Mesa", "AZ", 0, 9000)
                self.assertTrue(result["retryable"])
                self.assertFalse(result["blocked"])
                self.assertNotIn("http_status", result)
                self.assertNotIn("retry_after", result)
                self.assertNotRegex(str(result), r"https|secret|example|403")
        self.fallback.assert_not_called()

    def test_invalid_cache_is_closed_before_reuse(self):
        for url, version, title in [
            ("https://crexi.com/", -1, "Crexi"),
            ("https://crexi.com/", 2, "Just a moment..."),
            ("https://evilcrexi.com/", 2, "Crexi"),
            ("https://crexi.com.example.org/", 2, "Crexi"),
            ("https://example.org/?next=crexi.com", 2, "Crexi"),
        ]:
            with self.subTest(url=url, version=version), patch.object(crexi.proxy_runtime, "generation", return_value=2):
                old = Mock(url=url)
                old.is_closed.return_value = False
                old.title.return_value = title
                crexi._api_tls.cache = {"pg": old, "version": version}
                self.new.reset_mock()
                self.assertIs(crexi._api_page(), self.page)
                old.close.assert_called_once()
                self.assertIs(crexi._api_page(), self.page)
                self.new.assert_called_once()
                self.page.close.assert_not_called()

    def test_challenge_or_failed_settle_does_not_leak_or_cache_page(self):
        self.page.title.return_value = "Just a moment..."
        for error in (None, RuntimeError("closed during settle")):
            with self.subTest(error=error):
                self.page.close.reset_mock()
                self.page.wait_for_timeout.side_effect = error
                result = crexi.search_candidates("Mesa", "AZ", 0, 9000)
                self.assertEqual(result["status"], "fail")
                self.assertEqual(result["blocked"], error is None)
                self.assertNotIn("403", result["message"])
                self.assertNotIn("http_status", result)
                self.page.close.assert_called_once()
                self.page.evaluate.assert_not_called()
                self.assertFalse(getattr(crexi._api_tls, "cache", {}).get("pg"))
        self.fallback.assert_not_called()
