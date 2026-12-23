import unittest
from unittest.mock import Mock, patch

from server.source_progress import detail_issue
from server.steps import crexi


class CrexiDiagnostics(unittest.TestCase):
    url = "https://www.crexi.com/lease/properties/42/example"

    def fetch(self, page, error=None):
        with patch.object(crexi.browser, "new_page", return_value=page), \
                patch.object(crexi.browser, "safe_close"), \
                patch.object(crexi.browser, "note_navigation_error"), \
                patch.object(crexi, "open_page", side_effect=error, return_value=None):
            return crexi.fetch_broker_info(self.url)

    def test_navigation_failure(self):
        result = self.fetch(Mock(), TimeoutError("sensitive URL"))
        self.assertEqual(detail_issue(result), "详情页导航（TimeoutError）")
        self.assertNotIn("sensitive", str(result))
        self.assertNotIn("retryable", result)
        self.assertEqual(result["status"], "fail")

    def test_render_failure(self):
        page = Mock()
        page.title.side_effect = type("SensitiveName", (Exception,), {})("sensitive URL")
        result = self.fetch(page)
        self.assertEqual(page.title.call_count, 22)
        self.assertEqual(detail_issue(result), "详情页套间等待（其他异常）")
        self.assertNotIn("sensitive", str(result).lower())

    def test_whitelist_and_priority(self):
        info = dict(detail_stage="导航", detail_error="sensitive")
        self.assertNotIn("sensitive", detail_issue(info))
        info.update(detail_error="TimeoutError", http_status=403)
        self.assertEqual(detail_issue(info), "详情页 HTTP 403")
        self.assertEqual(detail_issue(crexi.fetch_broker_info("invalid")), "详情页挂牌编号（编号缺失）")
