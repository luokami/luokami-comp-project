"""隔离 Google Maps 受限处理，不访问站点和业务库。"""
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import tests
from server.steps import streetview as sv


class MapsLimitsTests(unittest.TestCase):
    address = "1040 Elm Ave Ste 308, Long Beach CA 90813-3267"

    def setUp(self):
        from tests.maps_capture_fixture import inline_capture
        self.enterContext(patch.object(sv, "_execute_maps_capture", side_effect=inline_capture))
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(sv.config, "SHOTS_DIR", root))
        self.enterContext(patch.object(sv, "_MAPS_COOLDOWNS", {}))
        self.enterContext(patch.object(sv, "_MAPS_FAILURE_STREAK", 0))
        self.enterContext(patch.object(sv, "_MAPS_CAPTURE_LOCK", threading.Lock()))
        self.page = Mock(url="https://www.google.com/maps/search/?query=hidden&token=secret")
        self.page.screenshot.return_value = b"\x89PNG\r\n\x1a\n"
        self.page.evaluate.return_value = "You're seeing a limited view of Google Maps"
        self.open = self.enterContext(patch.object(sv, "new_maps_page", return_value=self.page))
        self.close = self.enterContext(patch.object(sv, "close_maps_page"))
        self.enterContext(patch.object(sv, "stop_requested", return_value=False))
        self.enterContext(patch.object(sv, "read_with_recovery", side_effect=lambda fn: fn()))

    def test_closed_connection_gets_one_fresh_page_after_close(self):
        self.page.evaluate.return_value = "Google Maps"
        error = RuntimeError("net::ERR_CONNECTION_CLOSED secret")
        with patch.object(sv, "_capture_street_views", side_effect=[error, ["front.png"]]), \
                patch.object(sv, "interruptible_sleep") as sleep:
            sleep.side_effect = lambda delay: self.close.assert_called_once()
            self.assertEqual(sv._read_maps_serial(self.address, "r2751", []), ["front.png"])
            sleep.assert_called_once_with(5)
        self.assertEqual(self.open.call_count, 2)
        self.assertEqual(self.close.call_count, 2)

    def test_closed_twice_is_technical_and_redacted(self):
        self.page.evaluate.return_value = "Google Maps"
        with patch.object(sv, "_capture_street_views", side_effect=RuntimeError("ERR_CONNECTION_CLOSED secret")), \
                patch.object(sv, "interruptible_sleep"):
            result = sv._read_maps_serial(self.address, "r2751", [])
        self.assertEqual(self.open.call_count, 2)
        self.assertEqual(result["maps_access"]["kind"], "capture_error")
        self.assertIn("ERR_CONNECTION_CLOSED", result["message"])
        self.assertNotIn("secret", str(result))

    def test_closed_does_not_retry_limited_page(self):
        with patch.object(sv, "_capture_street_views", side_effect=RuntimeError("ERR_CONNECTION_CLOSED")), \
                patch.object(sv, "interruptible_sleep") as sleep:
            result = sv._read_maps_serial(self.address, "r2751", [])
        self.assertEqual(result["maps_access"]["kind"], "limited_view")
        self.open.assert_called_once()
        sleep.assert_not_called()

    def test_small_remaining_budget_suppresses_retry(self):
        self.page.evaluate.return_value = "Google Maps"
        for error, kind in [(RuntimeError("ERR_CONNECTION_CLOSED"), "capture_error"),
                            (sv.PlaywrightTimeout("timeout"), "capture_timeout")]:
            self.open.reset_mock()
            with patch.object(sv, "_worker_deadline", sv.time.monotonic()+30), \
                    patch.object(sv, "_capture_street_views", side_effect=error), \
                    patch.object(sv, "interruptible_sleep") as sleep:
                result = sv._read_maps_serial(self.address, "r2149", [])
            self.assertEqual(result["maps_access"]["kind"], kind)
            self.open.assert_called_once()
            sleep.assert_not_called()

    def test_limited_diagnostic_is_not_an_ai_photo_and_survives_cooldown(self):
        with patch.object(sv, "_capture_street_views", return_value=[]), \
                patch.object(sv.deepseek_client, "compare_images") as compare:
            result = sv.check_street_view(self.address, tag="r2149", photos=["source.jpg"])
            again = sv._read_maps(self.address.replace("Ste 308", "Ste309"), "r2", [])
            compare.assert_not_called()
        self.open.assert_called_once()
        self.assertTrue(result["blocked"])
        self.assertEqual(result["screenshot"], "")
        self.assertEqual(result["extra_shots"], [])
        access = result["maps_access"]
        self.assertEqual(access["kind"], "limited_view")
        self.assertNotIn("secret", access["url"])
        self.assertTrue(Path(access["screenshot"]).is_file())
        self.assertEqual(again["maps_access"]["screenshot"], access["screenshot"])
        self.assertEqual(sv._maps_cooldown("1041 Elm Ave, Long Beach CA 90813")["scope"], "global")
        self.assertEqual(access["matched_text"], ["limited view of google maps"])
        self.assertNotIn("hidden", str(access))
        self.assertIn("本地全局冷却", result["message"])
        self.assertIn("不保证", result["message"])

    def test_challenge_pauses_all_buildings_then_expires(self):
        self.page.evaluate.return_value = "Our systems have detected unusual traffic"
        with patch.object(sv.time, "monotonic", return_value=10) as clock, \
                patch.object(sv, "_capture_street_views", return_value=[]):
            sv._read_maps(self.address, "r1", [])
            other = sv._read_maps("123 Main St", "r2", [])
            self.assertEqual(other["maps_access"]["kind"], "challenge")
            self.open.assert_called_once()
            clock.return_value = 131
            self.assertIsNone(sv._maps_cooldown("123 Main St"))

    def test_recaptcha_footer_does_not_trip_challenge(self):
        self.page.evaluate.return_value = "This site is protected by reCAPTCHA and the Google Privacy Policy"
        self.assertFalse(sv._google_blocked(self.page))

    def test_limited_no_place_does_not_wait_or_reopen(self):
        with patch.object(sv, "_google_throttle"), patch.object(sv, "_goto_retry"), \
                patch.object(sv, "_geocode", return_value=None):
            result = sv._read_maps(self.address, "r1", [])
        self.assertTrue(result["blocked"])
        self.page.wait_for_url.assert_not_called()
        self.open.assert_called_once()

    def test_stop_during_throttle_never_navigates(self):
        with patch.object(sv, "_google_throttle", return_value=False), patch.object(sv, "_goto_retry") as go:
            self.assertIsNone(sv._open_address_view(self.page, self.address))
            go.assert_not_called()

    def test_backoff_escalates_caps_and_cached_reads_do_not_extend_it(self):
        with patch.object(sv.time, "monotonic", return_value=10) as clock, \
                patch.object(sv, "_capture_street_views", return_value=[]):
            for expected in (60, 120, 240, 480, 900, 900):
                result = sv._read_maps(self.address, "r", [])
                self.assertEqual(result["maps_access"]["retry_after_s"], expected)
                until = sv._MAPS_COOLDOWNS[None][0]
                count = self.open.call_count
                sv._read_maps("another address", "other", [])
                self.assertEqual(self.open.call_count, count)
                self.assertEqual(sv._MAPS_COOLDOWNS[None][0], until)
                clock.return_value = until + 1

    def test_real_success_resets_backoff_but_partial_restriction_does_not(self):
        with patch.object(sv.time, "monotonic", return_value=10) as clock, \
                patch.object(sv, "_capture_street_views", return_value=["valid.png"]):
            # 保留本轮已经获得的有效图，但后续视角受限仍全局退避。
            self.assertEqual(sv._read_maps(self.address, "r", []), ["valid.png"])
            self.assertEqual(sv._MAPS_FAILURE_STREAK, 1)
            self.assertIsNotNone(sv._maps_cooldown("other"))
            clock.return_value = 71
            self.page.evaluate.return_value = "Google Street View"
            self.assertEqual(sv._read_maps(self.address, "r", []), ["valid.png"])
            self.assertEqual(sv._MAPS_FAILURE_STREAK, 0)
            self.assertIsNone(sv._maps_cooldown("other"))
            self.page.evaluate.return_value = "limited view of Google Maps"
            clock.return_value = 72
            sv._read_maps(self.address, "r", [])
            self.assertEqual(sv._maps_cooldown("other")["retry_after_s"], 60)

    def test_both_entrypoints_share_one_capture_slot(self):
        entered, waiting, release = threading.Event(), threading.Event(), threading.Event()
        real_lock = threading.Lock()
        gate = Mock()

        def acquire(timeout):
            if real_lock.locked():
                waiting.set()
            return real_lock.acquire(timeout=timeout)

        gate.acquire.side_effect = acquire
        gate.release.side_effect = real_lock.release
        calls = []

        def capture(*args, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                entered.set()
                if not release.wait(3):
                    raise AssertionError("test capture was not released")
            else:
                # 下一入口取页之前，前一入口必须先落盘并关闭整个专用 context。
                self.close.assert_called_once_with(self.page)
            return ["valid.png"]

        self.page.evaluate.return_value = "Google Street View"
        with patch.object(sv, "_MAPS_CAPTURE_LOCK", gate), \
                patch.object(sv, "_capture_street_views", side_effect=capture), \
                ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(sv._read_maps, self.address, "r", [])
            try:
                self.assertTrue(entered.wait(2))
                second = pool.submit(sv.capture_address_main, "other", "a")
                self.assertTrue(waiting.wait(2))
                self.open.assert_called_once()
                self.close.assert_not_called()
                self.assertEqual(len(calls), 1)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=3), ["valid.png"])
            self.assertEqual(second.result(timeout=3)["status"], "pass")
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.open.call_count, 2)
        self.assertEqual(self.close.call_count, 2)

    def test_cooldown_is_rechecked_after_slot_acquisition(self):
        gate = Mock()

        def acquire(timeout):
            sv._mark_restricted(self.page, self.address, "r", "limited_view")
            return True

        gate.acquire.side_effect = acquire
        with patch.object(sv, "_MAPS_CAPTURE_LOCK", gate):
            result = sv._read_maps("other", "r", [])
        self.assertEqual(result["maps_access"]["kind"], "limited_view")
        self.open.assert_not_called()
        gate.release.assert_called_once()

    def test_stop_while_queued_never_opens_a_page(self):
        gate = Mock()
        with patch.object(sv, "_MAPS_CAPTURE_LOCK", gate), \
                patch.object(sv, "stop_requested", side_effect=[False, True]):
            gate.acquire.return_value = False
            result = sv._read_maps(self.address, "r", [])
        self.assertEqual(result["maps_access"]["kind"], "stopped")
        self.open.assert_not_called()
        gate.release.assert_not_called()

    def test_busy_queue_is_bounded_without_creating_a_global_cooldown(self):
        lock = sv._MAPS_CAPTURE_LOCK
        lock.acquire()
        try:
            with patch.object(sv, "_MAPS_QUEUE_TIMEOUT", 0.001):
                for call in (lambda: sv._read_maps(self.address, "r", []),
                             lambda: sv.capture_address_main("other")):
                    self.assertEqual(call()["maps_access"]["kind"], "busy")
                self.open.assert_not_called()
                self.assertEqual(sv._MAPS_COOLDOWNS, {})
        finally:
            lock.release()

    def test_slot_released_when_page_creation_raises(self):
        self.open.side_effect = RuntimeError("offline page creation failure")
        for entry in (lambda: sv._read_maps(self.address, "r", []),
                      lambda: sv.capture_address_main(self.address)):
            with self.assertRaises(RuntimeError):
                entry()
            self.assertTrue(sv._MAPS_CAPTURE_LOCK.acquire(blocking=False))
            sv._MAPS_CAPTURE_LOCK.release()

    def test_context_close_failure_releases_slot_without_retrying(self):
        self.page.evaluate.return_value = "Google Street View"
        self.close.side_effect = RuntimeError("context did not close")
        with patch.object(sv, "_capture_street_views", return_value=["valid.png"]):
            with self.assertRaisesRegex(RuntimeError, "context did not close"):
                sv._read_maps(self.address, "r", [])
        self.open.assert_called_once()
        self.assertTrue(sv._MAPS_CAPTURE_LOCK.acquire(blocking=False))
        sv._MAPS_CAPTURE_LOCK.release()

    def test_evidence_survives_screenshot_failure_and_never_saves_raw_body(self):
        self.page.evaluate.return_value = "account=secret@example.test limited view of Google Maps token=abc"
        self.page.screenshot.side_effect = RuntimeError("no screenshot")
        access = sv._mark_restricted(self.page, self.address, "r", "limited_view")
        self.assertEqual(access["matched_text"], ["limited view of google maps"])
        self.assertEqual(access["screenshot"], "")
        self.assertNotIn("secret", str(access))
        self.assertNotIn("abc", str(access))

    def test_legacy_two_item_evidence_is_supported(self):
        access = sv._mark_restricted(self.page, self.address, "r", "limited_view",
                                     ("https://www.google.com/maps", b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(access["matched_text"], [])
        self.assertTrue(Path(access["screenshot"]).is_file())

    def test_empty_capture_does_not_reset_backoff(self):
        sv._MAPS_FAILURE_STREAK = 3
        self.page.evaluate.return_value = "Google Maps"
        with patch.object(sv, "_capture_street_views", return_value=[]):
            self.assertEqual(sv._read_maps(self.address, "r", []), [])
        self.assertEqual(sv._MAPS_FAILURE_STREAK, 3)

    def test_panorama_shaped_url_does_not_override_limited_body(self):
        self.page.url = "https://www.google.com/maps/@35,-118,3a,90y,0h,96t/data=!1smain!2e0!6s"
        with patch.object(sv, "_google_throttle", return_value=True), \
                patch.object(sv, "_goto_retry") as go:
            with self.assertRaises(sv.GoogleMapsLimitedError):
                sv._view_near(self.page, (35, -118))
        self.assertEqual(go.call_count, 1)
        self.page.wait_for_url.assert_not_called()

    def test_canvas_timeouts_without_images_are_technical(self):
        self.page.evaluate.return_value = "Google Street View"
        self.page.wait_for_function.side_effect = sv.PlaywrightTimeout("canvas")
        with (
            patch.object(sv, "_open_address_view", return_value=(35, -118, 0, "main", (35.0002, -118))),
            patch.object(sv, "_google_throttle", return_value=True),
            patch.object(sv, "_goto_retry"),
            patch.object(sv, "_side_view", return_value=None),
        ):
            result = sv._read_maps_serial(self.address, "r2149", [])
        self.assertEqual(result["maps_access"]["kind"], "capture_timeout")
        self.assertEqual(self.open.call_count, 2)

    def test_partial_views_register_restriction_once_and_stop_other_addresses(self):
        self.page.url = "https://www.google.com/maps/@35,-118,3a,90y,0h,96t/data=!1smain!2e0!6s"
        self.page.evaluate.return_value = "Google Street View"
        error = sv.GoogleMapsLimitedError(evidence=("https://www.google.com/maps", None,
                                                    ["limited view of google maps"]))
        with patch.object(sv, "_open_address_view", return_value=(35, -118, 0, "main", (35.0002, -118))), \
                patch.object(sv, "_google_throttle", return_value=True), \
                patch.object(sv, "_goto_retry"), patch.object(sv, "shot", return_value="valid.png"), \
                patch.object(sv, "_usable_street_image", return_value=True), \
                patch.object(sv, "_crop_clean", side_effect=lambda path: path), \
                patch.object(sv, "_side_view", side_effect=error), \
                patch.object(sv, "_mark_restricted", wraps=sv._mark_restricted) as mark:
            self.assertEqual(sv._read_maps(self.address, "r", []), ["valid.png"])
            mark.assert_called_once()
            self.assertEqual(sv._MAPS_FAILURE_STREAK, 1)
            self.assertTrue(sv._read_maps("other", "r2", [])["blocked"])
        self.open.assert_called_once()

    def test_limited_appearing_while_waiting_for_panorama_is_not_returned_as_valid(self):
        self.page.url = "https://www.google.com/maps/@35,-118,18z"
        self.page.evaluate.return_value = "Google Maps"

        def panorama_loaded(*args, **kwargs):
            self.page.url = "https://www.google.com/maps/@35,-118,3a,90y,0h,96t/data=!1smain!2e0!6s"
            self.page.evaluate.return_value = "limited view of Google Maps"

        self.page.wait_for_url.side_effect = panorama_loaded
        with patch.object(sv, "_google_throttle", return_value=True), patch.object(sv, "_goto_retry") as go:
            with self.assertRaises(sv.GoogleMapsLimitedError):
                sv._view_near(self.page, (35, -118))
        self.assertEqual(go.call_count, 1)
        self.page.wait_for_url.assert_called_once()

    def test_ai_comparison_runs_outside_capture_slot(self):
        self.page.evaluate.return_value = "Google Street View"

        def compare(*args, **kwargs):
            self.assertTrue(sv._MAPS_CAPTURE_LOCK.acquire(blocking=False))
            sv._MAPS_CAPTURE_LOCK.release()
            return {"conclusion": "pass", "valid_views": [1]}

        with patch.object(sv, "_capture_street_views", return_value=["valid.png"]), \
                patch.object(sv.deepseek_client, "compare_images", side_effect=compare), \
                patch.object(sv, "_select_views", return_value=(["selected.png"], [])):
            result = sv.check_street_view(self.address, photos=["original.jpg"])
        self.assertEqual(result["status"], "pass")
