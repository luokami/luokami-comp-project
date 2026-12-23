"""CBRE 分段计时与停止行为。仅用假时钟、假页面，不发出站点请求。"""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import tests
from server.steps import cbre


class ListStages(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.page = Mock()
        self.page.goto.return_value = SimpleNamespace(status=200)
        self.page.reload.return_value = SimpleNamespace(status=200)
        self.page.wait_for_timeout.side_effect = self.advance
        self.enterContext(patch.object(cbre, "time", SimpleNamespace(monotonic=lambda: self.now)))
        self.enterContext(patch.object(cbre.browser, "new_page_in", return_value=self.page))
        self.close = self.enterContext(patch.object(cbre.browser, "safe_close"))
        self.shot = self.enterContext(patch.object(cbre.browser, "shot", return_value=""))
        self.enterContext(patch.object(cbre.browser, "stop_requested", return_value=False))
        self.enterContext(patch.object(cbre, "note_navigation_error", return_value=False))

    def advance(self, milliseconds):
        self.now += milliseconds / 1000

    def search(self):
        result = cbre.search_candidates("Mesa", "AZ", 0, 5000, page=2)
        self.close.assert_called_once_with(self.page)
        return result

    def test_navigation_timeout_does_not_repeat_goto_or_expose_secrets(self):
        def fail(url, *, timeout, wait_until):
            self.assertEqual(timeout, 20000)
            self.advance(timeout)
            raise TimeoutError("https://proxy.invalid/?secret=private")

        self.page.goto.side_effect = fail
        result = self.search()
        self.assertEqual(result["status"], "fail")
        self.assertTrue(result["retryable"])
        self.assertIn("导航 20.0 秒", result["message"])
        self.assertNotIn("private", str(result))
        self.page.reload.assert_not_called()
        self.page.wait_for_function.assert_not_called()
        self.shot.assert_not_called()

    def test_skeleton_gets_one_reload_and_no_second_slow_pipeline_retry(self):
        def load(*args, **kwargs):
            self.advance(12000)
            return SimpleNamespace(status=200)

        self.page.goto.side_effect = self.page.reload.side_effect = load
        self.page.wait_for_function.side_effect = lambda *a, **kw: self.advance(kw["timeout"])
        self.page.evaluate.side_effect = lambda js: "Loading" if "=> document.body.innerText" in js else False
        self.page.get_by_role.return_value.first.click.side_effect = TimeoutError
        result = self.search()
        self.assertEqual(self.page.reload.call_count, 1)
        self.assertEqual(result["stage_ms"]["首屏渲染"], 22000)
        self.assertEqual(result["stage_ms"]["重载"], 12000)
        self.assertIn("Office 筛选控件", result["message"])
        self.assertFalse(result["retryable"])
        self.assertFalse(result.get("not_found"))

    def test_direct_query_body_timeout_has_its_own_stage(self):
        def direct(pg, *args, query, **kwargs):
            query["office_response"] = SimpleNamespace(
                status=200, headers={"content-type": "application/json"}, request=object())
            return True

        with patch.object(cbre, "_open", side_effect=direct):
            result = self.search()
        self.assertEqual(result["status"], "fail")
        self.assertIn("Office 查询正文", result["message"])
        self.assertLessEqual(self.now, 10.1)
        self.page.get_by_role.assert_not_called()

    def test_remaining_budget_covers_stability_samples(self):
        self.page.evaluate.side_effect = lambda js: [] if js == cbre._CARDS_JS else "Loading"
        with patch.object(cbre, "_open", side_effect=lambda *a, **kw: self.advance(63500)), \
                patch.object(cbre, "_apply_office_filter"):
            result = self.search()
        self.assertIn("挂牌渲染", result["message"])
        self.assertEqual(self.now, 65)
        self.assertFalse(result["retryable"])
        self.assertEqual(result["candidates"], [])
        self.shot.assert_not_called()

    def test_slow_validated_page_kept_without_more_screenshot_wait(self):
        card = {"url": "https://www.cbre.com/properties/details/US-XX-1/mesa",
                "text": "Office For Lease\n123 Example St\nMesa, AZ 85201\n1,250 sqft"}
        self.page.evaluate.side_effect = lambda js: [card] if js == cbre._CARDS_JS else card["text"]
        with patch.object(cbre, "_open", side_effect=lambda *a, **kw: self.advance(51000)), \
                patch.object(cbre, "_apply_office_filter"):
            result = self.search()
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["candidates"][0]["listing_url"], card["url"])
        self.shot.assert_not_called()

    def test_blocked_response_preserved_without_reload(self):
        self.page.goto.return_value = SimpleNamespace(status=429, headers={"Retry-After": "90"})
        result = self.search()
        self.assertTrue(result["blocked"])
        self.assertEqual(result["http_status"], 429)
        self.assertEqual(result["retry_after"], "90")
        self.page.reload.assert_not_called()
