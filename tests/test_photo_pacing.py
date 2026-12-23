"""本地模拟时钟、站点许可、图片与拒绝响应，禁止启动浏览器或访问网络。"""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import httpx

import tests
from server.photo_pacing import PhotoPacing
from server.shared_pacing import SharedPacing
from server.steps import listing_photo_capture, streetview as sv


class PhotoPacingTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.clock = lambda: self.now
        self.pacing = SharedPacing(False, clock=self.clock)
        self.page = Mock()
        self.get = self.page.context.request.get
        self.capture = self.enterContext(patch.object(listing_photo_capture, "capture_listing_photos"))
        self.enterContext(patch.object(sv.request_log, "_write"))
        self.enterContext(patch.object(sv.loaded_photos, "get", return_value=None))
        self.enterContext(patch.object(sv.loaded_photos, "put"))
        self.enterContext(patch.multiple(
            sv, SharedPacing=lambda: self.pacing, new_page=lambda: self.page, safe_close=Mock(),
            PhotoPacing=lambda *a, **kw: PhotoPacing(*a, clock=self.clock, **kw),
            _save_photo=lambda body, tag, i: f"image{i}", dedupe_photos=list,
            stop_requested=lambda: False, interruptible_sleep=self.advance))
        self.listing = "https://www.cityfeet.com/cont/listing/example/100"

    def advance(self, delay):
        self.assertFalse(self.pacing.read_busy("cityfeet", vendor="costar"))
        self.now += delay

    def test_each_request_including_retry_obeys_vendor_and_listing_slots(self):
        starts = []
        def read(*args, **kwargs):
            starts.append(self.now)
            self.assertTrue(self.pacing.read_busy("loopnet", vendor="costar"))
            self.assertTrue(self.pacing.read_busy("cityfeet"))
            self.assertFalse(self.pacing.read_busy("cbre"))
            return SimpleNamespace(status=502 if len(starts) == 1 else 200, body=lambda: b"x"*9000)

        self.get.side_effect = read
        with self.pacing.try_acquire("loopnet", 12, vendor="costar", vendor_gap=5) as slot:
            self.assertTrue(slot.acquired)
        self.assertEqual(sv.download_photo_urls(["a", "b"], "r1", self.listing), ["image0", "image1"])
        self.assertEqual(starts, [5, 7, 9])
        with self.pacing.try_acquire("cityfeet", 6, vendor="costar", vendor_gap=5) as slot:
            self.assertFalse(slot.acquired)
            self.assertEqual(slot.wait, 6)

    def test_denial_stops_gallery_keeps_good_photo_and_respects_retry_after(self):
        for status in (403, 429):
            with self.subTest(status=status):
                self.get.reset_mock()
                self.get.side_effect = [
                    SimpleNamespace(status=200, body=lambda: b"x"*9000),
                    SimpleNamespace(status=404),
                    SimpleNamespace(status=status, headers={"Retry-After": "240"})]
                photos = sv.download_photo_urls(["a", "b", "c", "d"], "r1", self.listing)
                self.assertEqual(photos, ["image0"])
                self.assertEqual(self.get.call_count, 3)
                self.capture.assert_not_called()
                self.assertEqual(sv.download_photo_urls(["e"], "r2", self.listing), [])
                self.assertEqual(self.get.call_count, 3)
                with self.pacing.try_acquire("cityfeet", 6) as slot:
                    self.assertTrue(slot.cooling)
                    self.assertEqual(slot.wait, 240)
                self.now += 241

    def test_denial_exceptions_stop_assets_and_queued_rendered_fallback(self):
        for status, reason in ((403, "Forbidden"), (429, "Too Many Requests")):
            for message in (f"HTTP {status}", f"HTTP/1.1 {status} {reason}",
                            f"status code: {status}", f"CONNECT response: {status}",
                            f"APIRequestContext.get: {status} {reason}"):
                with self.subTest(message=message):
                    self.get.reset_mock()
                    self.get.side_effect = [SimpleNamespace(status=404), httpx.ConnectError(message)]
                    self.assertEqual(sv.download_photo_urls(["a", "b", "c"], "r1", self.listing), [])
                    self.assertEqual([call.args[0] for call in self.get.call_args_list], ["a", "b"])
                    self.capture.assert_not_called()
                    with self.pacing.try_acquire("cityfeet", 6) as slot:
                        self.assertTrue(slot.cooling)
                        self.assertEqual(slot.wait, 180)
                    self.assertEqual(sv.download_photo_urls(["d"], "r2", self.listing), [])
                    self.assertEqual(self.get.call_count, 2)
                    self.capture.assert_not_called()
                    self.now += 181

    def test_structured_denial_exceptions_respect_retry_after(self):
        for status in (403, 429):
            with self.subTest(status=status):
                self.get.reset_mock()
                response = httpx.Response(status, headers={"Retry-After": "240"})
                self.get.side_effect = httpx.HTTPStatusError(
                    "request rejected", request=httpx.Request("GET", self.listing), response=response)
                self.assertEqual(sv.download_photo_urls(["a", "b"], "r1", self.listing), [])
                self.assertEqual(self.get.call_count, 1)
                self.capture.assert_not_called()
                with self.pacing.try_acquire("cityfeet", 6) as slot:
                    self.assertTrue(slot.cooling)
                    self.assertEqual(slot.wait, 240)
                self.now += 241

    def test_ordinary_network_exception_retries_without_treating_url_digits_as_status(self):
        self.get.side_effect = [httpx.ConnectError("connection reset: https://images.example/403/429.jpg"),
                                SimpleNamespace(status=200, body=lambda: b"x"*9000)]
        self.assertEqual(sv.download_photo_urls(["a"], "r1", self.listing), ["image0"])
        self.assertEqual([call.args[0] for call in self.get.call_args_list], ["a", "a"])
        self.capture.assert_not_called()
        with self.pacing.try_acquire("cityfeet", 6) as slot:
            self.assertFalse(slot.cooling)

    def test_persistent_network_exception_has_bounded_retries(self):
        self.get.side_effect = httpx.ConnectError("connection reset")
        self.assertEqual(sv.download_photo_urls(["a", "b", "c"], "r1", self.listing,
                                               allow_rendered=False), [])
        self.assertEqual([call.args[0] for call in self.get.call_args_list], ["a", "a", "b", "b", "c"])
        self.capture.assert_not_called()
        with self.pacing.try_acquire("cityfeet", 6) as slot:
            self.assertFalse(slot.cooling)

    def test_stop_during_wait_does_not_issue_request(self):
        with self.pacing.try_acquire("cityfeet", 6):
            pass
        with patch.object(sv, "stop_requested", side_effect=lambda: self.now > 0):
            self.assertEqual(sv.download_photo_urls(["front"], "r1", self.listing), [])
        self.get.assert_not_called()
        self.capture.assert_not_called()

    def test_queue_budget_shared_across_gallery(self):
        gate = PhotoPacing("cityfeet", self.pacing, clock=self.clock)
        with self.pacing.try_acquire("cityfeet", 34):
            pass
        with gate.acquire(lambda: False, self.advance) as slot:
            self.assertTrue(slot.acquired)
        with gate.acquire(lambda: False, self.advance) as slot:
            self.assertIsNone(slot)
        self.assertEqual(gate.reason, "photo_queue_timeout")
        self.assertEqual(self.now, 34)

    def test_capture_waits_for_asset_slot_but_never_holds_lock_during_sleep(self):
        gate = PhotoPacing("cityfeet", self.pacing, clock=self.clock, page=True)
        with self.pacing.try_acquire("cityfeet", 2):
            pass
        with gate.acquire(lambda: False, self.advance) as slot:
            self.assertTrue(slot.acquired)
            self.assertEqual(self.now, gate.gap)
