"""只模拟图片响应，不启动浏览器、不联网、不写入真实照片。"""
import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

import tests
from server.steps import streetview as sv


class ListingPhotoDownloadRetry(unittest.TestCase):
    def setUp(self):
        self.page = Mock()
        self.get = self.page.context.request.get
        self.close = Mock()
        self.stop = Mock(return_value=False)
        self.save = Mock(side_effect=lambda body, tag, index: f"photo{index}.jpg")
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.multiple(
            sv, new_page=lambda: self.page, safe_close=self.close, stop_requested=self.stop,
            _save_photo=self.save, dedupe_photos=lambda paths: paths))

    @staticmethod
    def response(status=200, size=9000):
        response = Mock(status=status)
        response.body.return_value = b"x" * size
        return response

    def test_exteriors_retried_in_place_in_original_order(self):
        self.get.side_effect = [self.response(502), self.response(),
                                sv.PlaywrightTimeout("private token"), self.response(), self.response()]
        result = sv.download_photo_urls(["front", "door", "room"], "r1084", referer="https://example.org/")
        self.assertEqual(result, ["photo0.jpg", "photo1.jpg", "photo2.jpg"])
        self.assertEqual([(c.args[0], c.kwargs["timeout"]) for c in self.get.call_args_list],
                         [("front", 20000), ("front", 10000), ("door", 20000), ("door", 10000), ("room", 20000)])
        self.assertIn("序号 00 下载失败：HTTP 502", self.output.getvalue())
        self.assertIn("序号 01 下载失败：TimeoutError", self.output.getvalue())
        self.assertNotIn("private", self.output.getvalue())
        self.close.assert_called_once_with(self.page)

    def test_retries_use_existing_request_budget_and_do_not_retry_third_image(self):
        self.get.side_effect = [RuntimeError("net::ERR_CONNECTION_RESET"), self.response(503),
                                sv.httpx.ReadError("reset"), self.response(), self.response(502), self.response()]
        result = sv.download_photo_urls(["a", "b", "c", "d", "e", "f"], "r12", limit=2)
        self.assertEqual(result, ["photo1.jpg", "photo3.jpg"])
        self.assertEqual([c.args[0] for c in self.get.call_args_list], ["a", "a", "b", "b", "c", "d"])

    def test_bad_images_or_local_errors_can_continue_without_retry(self):
        for failure in (self.response(404), self.response(size=900), ValueError("private token")):
            with self.subTest(failure=type(failure).__name__):
                self.get.reset_mock()
                self.get.side_effect = [failure, self.response()]
                self.assertEqual(sv.download_photo_urls(["a", "b"], "r1"), ["photo1.jpg"])
                self.assertEqual(self.get.call_count, 2)
        self.assertNotIn("private", self.output.getvalue())

    def test_denials_stop_remaining_assets_even_without_a_source_slot(self):
        for status in (403, 429):
            for failure in (self.response(status), sv.httpx.ProxyError(f"HTTP {status} denied")):
                with self.subTest(status=status, failure=type(failure).__name__):
                    self.get.reset_mock()
                    self.get.side_effect = [failure, self.response()]
                    self.assertEqual(sv.download_photo_urls(["a", "b"], "r1"), [])
                    self.get.assert_called_once()

    def test_stop_during_first_read_skips_retry_and_remaining_urls(self):
        def interrupted(*args, **kwargs):
            self.stop.return_value = True
            raise sv.PlaywrightTimeout("stopped")

        self.get.side_effect = interrupted
        self.assertEqual(sv.download_photo_urls(["a", "b"], "r1"), [])
        self.get.assert_called_once()
        self.close.assert_called_once_with(self.page)
