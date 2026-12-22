"""隔离 Google Maps 受限处理，不访问站点和业务库。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import tests
from server.steps import streetview as sv


class MapsLimitsTests(unittest.TestCase):
    address = "1040 Elm Ave Ste 308, Long Beach CA 90813-3267"

    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(sv.config, "SHOTS_DIR", root))
        self.enterContext(patch.object(sv, "_MAPS_COOLDOWNS", {}))
        self.page = Mock(url="https://www.google.com/maps/search/?query=hidden&token=secret")
        self.page.screenshot.return_value = b"\x89PNG\r\n\x1a\n"
        self.page.evaluate.return_value = "You're seeing a limited view of Google Maps"
        self.open = self.enterContext(patch.object(sv, "new_page", return_value=self.page))
        self.enterContext(patch.object(sv, "safe_close"))
        self.enterContext(patch.object(sv, "stop_requested", return_value=False))
        self.enterContext(patch.object(sv, "read_with_recovery", side_effect=lambda fn: fn()))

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
        self.assertIsNone(sv._maps_cooldown("1041 Elm Ave, Long Beach CA 90813"))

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
