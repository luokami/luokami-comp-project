"""Offline tests of target geometry with browser navigation replaced by a fake."""
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from server.steps import streetview as sv


def panorama(lat, lon, heading, pano):
    return f"/@{lat},{lon},3a,90y,{heading}h,96t/data=!1s{pano}!2e0!6s"


class StreetTargetTests(unittest.TestCase):
    def test_retry_empty_or_timeout_with_fresh_page(self):
        for failure in ([], sv.PlaywrightTimeout("slow")):
            with patch.object(sv, "new_maps_page", side_effect=[1, 2]), patch.object(sv, "close_maps_page") as close, \
                    patch.object(sv, "_capture_street_views", side_effect=[failure, ["ok"]]) as take:
                self.assertEqual(sv._read_maps("120 Bishops Way, Ste #110, Brookfield WI 53005-0017", "r", []), ["ok"])
                take.assert_called_with(2, "120 Bishops Way, Brookfield WI 53005", "r")
                self.assertEqual(close.call_count, 2)

    def test_no_more_than_one_retry_or_none_when_blocked(self):
        for self.blocked in (False, True):
            with patch.object(sv, "new_maps_page"), patch.object(sv, "close_maps_page"), \
                    patch.object(sv, "_capture_street_views", return_value=[]) as take:
                result = sv._read_maps("123 Main St", "r", [])
                self.assertEqual(take.call_count, 1 if self.blocked else 2)
                if self.blocked:
                    from server.pipeline import _street_unavailable
                    self.assertTrue(_street_unavailable(result))
                    self.assertEqual(result["status"], "suspect")

    def setUp(self):
        from tests.maps_capture_fixture import inline_capture
        self.enterContext(patch.object(sv, "_execute_maps_capture", side_effect=inline_capture))
        self.enterContext(patch.object(sv, "_MAPS_COOLDOWNS", {}))
        self.enterContext(patch.object(sv, "_MAPS_FAILURE_STREAK", 0))
        self.page = Mock()
        self.goto = Mock()
        self.shot = Mock(side_effect=lambda page, tag: tag)
        self.blocked = False
        self.enterContext(patch.multiple(
            sv, _google_throttle=Mock(), _google_blocked=lambda page: self.blocked,
            _goto_retry=self.goto, stop_requested=lambda: False, shot=self.shot,
            _geocode=Mock(return_value=None), _crop_clean=lambda s: s,
            _usable_street_image=lambda s: True))

    def test_preview_coordinates_are_not_the_camera_or_heading(self):
        pano = "a" * 22
        preview = self.page.locator.return_value.first.locator.return_value.first
        preview.get_attribute.return_value = f"https://example.test/?panoid={pano}&yaw=180"

        def navigate(page, url, **kw):
            if "/search/" in url:
                page.url = "/place/address/data=!3d35.0002!4d-118.0"
            else:
                page.url = panorama(35, -118, 180, pano)

        self.goto.side_effect = navigate
        self.assertEqual(sv._open_address_view(self.page, "address"),
                         (35, -118, 0, pano, (35.0002, -118)))

    def test_shift_left_and_right_reaims_at_the_same_pin(self):
        pin = (35.0002, -118)
        self.enterContext(patch.object(sv, "_open_address_view", return_value=(35, -118, 0, "main", pin)))
        cameras = []

        def navigate(page, url, **kw):
            args = parse_qs(urlsplit(url).query)
            lat, lon = map(float, args["viewpoint"][0].split(","))
            if "pano" in args:
                pid, heading = args["pano"][0], int(args["heading"][0])
                cameras.append((lat, lon, heading, pid))
            else:
                pid, heading = ("left" if lon < -118 else "right"), 180
            page.url = panorama(lat, lon, heading, pid)

        self.goto.side_effect = navigate
        paths = sv._capture_street_views(self.page, "address", "r10")
        self.assertEqual(len(paths), 3)
        self.assertEqual(self.goto.call_count, 5)
        self.assertEqual([p[-1] for p in cameras], ["main", "left", "right"])
        for (lat, lon, heading, pid), path in zip(cameras, paths):
            self.assertAlmostEqual(heading, sv._bearing(lat, lon, *pin), delta=0.51)
            self.assertIn(f"_{heading}_{pid}", path)

    def test_map_or_drift_never_saved(self):
        self.enterContext(patch.object(sv, "_open_address_view", return_value=(35, -118, 0, "main")))
        for url in ("/@35,-118,17z", panorama(35, -118, 0, "other"),
                    panorama(35.1, -118, 0, "main"), panorama(35, -118, 162, "main")):
            self.page.url = url
            self.assertFalse(sv._capture_street_views(self.page, "address", "r10"))
        self.shot.assert_not_called()

    def test_repeated_or_far_panorama_uses_only_small_offsets(self):
        pin = (35.0002, -118)
        self.enterContext(patch.object(sv, "_open_address_view", return_value=(35, -118, 0, "main", pin)))
        self.enterContext(patch.object(sv, "_view_near", side_effect=[
            (35, -118, 0, "main"), (35.03, -118, 0, "other")]))

        def navigate(page, url, **kw):
            args = parse_qs(urlsplit(url).query)
            page.url = panorama(35, -118, int(args["heading"][0]), args["pano"][0])

        self.goto.side_effect = navigate
        paths = sv._capture_street_views(self.page, "address", "r10")
        self.assertEqual(paths, [f"r10_maps_review_35.0_-118.0_{h}_main" for h in (0, 342, 18)])

    def test_secondary_challenge_stops_without_requesting_another_angle(self):
        pin = (35.0002, -118)
        self.enterContext(patch.object(sv, "_open_address_view", return_value=(35, -118, 0, "main", pin)))

        def navigate(page, url, **kw):
            if "heading=" not in url:
                self.blocked = True
            page.url = panorama(35, -118, 0, "main")

        self.goto.side_effect = navigate
        self.assertEqual(len(sv._capture_street_views(self.page, "address", "r10")), 1)
        self.assertEqual(self.goto.call_count, 2)
        self.assertEqual(self.shot.call_count, 1)

    def test_reject_far_camera_and_blocked_page(self):
        for lat in (35.01, 35.000001):
            self.assertIsNone(sv._aim((35, -118, 0, "main"), (lat, -118)))
        self.blocked = True
        self.assertEqual(sv._capture_street_views(self.page, "address", "r10"), [])
        self.assertEqual(self.goto.call_count, 1)
        self.shot.assert_not_called()

    def test_limited_search_stops_before_geocoding_or_panorama_navigation(self):
        self.page.url = "/maps/search/?query=address"
        self.page.evaluate.return_value = "You're seeing a limited view of Google Maps. See more"
        self.page.wait_for_url.side_effect = sv.PlaywrightTimeout("no automatic place")
        with patch.object(sv, "_geocode") as geocode, patch.object(sv, "_view_near") as nearby:
            with self.assertRaises(sv.GoogleMapsLimitedError):
                sv._open_address_view(self.page, "address")
        geocode.assert_not_called()
        nearby.assert_not_called()

    def test_limited_search_reports_access_issue_without_fallback(self):
        self.page.url = "/maps/search/?query=address"
        self.page.evaluate.return_value = "You’re seeing a limited view of Google Maps. See more"
        self.page.wait_for_url.side_effect = sv.PlaywrightTimeout("no automatic place")
        with patch.object(sv, "_geocode", return_value=(35.0002, -118)), \
                patch.object(sv, "_view_near", return_value=None) as nearby:
            with self.assertRaises(sv.GoogleMapsLimitedError):
                sv._open_address_view(self.page, "address")
        nearby.assert_not_called()

    def test_limited_capture_stops_without_a_second_page(self):
        from server.pipeline import _street_unavailable
        with patch.object(sv, "new_maps_page"), patch.object(sv, "close_maps_page") as close, \
                patch.object(sv, "_capture_street_views", side_effect=sv.GoogleMapsLimitedError("受限视图")) as take:
            result = sv._read_maps("address", "r1084", ["original.jpg"])
        self.assertEqual(take.call_count, 1)
        self.assertEqual(close.call_count, 1)
        self.assertTrue(_street_unavailable(result))
        self.assertIn("访问失败", result["message"])
        self.assertEqual(result["photos"], ["original.jpg"])

    def test_late_limited_notice_is_remembered_before_coordinate_navigation(self):
        self.page.url = "/maps/search/?query=address"
        self.page.evaluate.side_effect = ["Search results", "You're seeing a limited view of Google Maps"]
        self.page.wait_for_url.side_effect = sv.PlaywrightTimeout("late details")
        with patch.object(sv, "_geocode", return_value=(35.0002, -118)), \
                patch.object(sv, "_open_search_place", return_value=None), \
                patch.object(sv, "_view_near", return_value=None):
            with self.assertRaises(sv.GoogleMapsLimitedError):
                sv._open_address_view(self.page, "address")

    def test_address_evidence_reports_limited_view_and_closes_page(self):
        with patch.object(sv, "new_maps_page", return_value=self.page), \
                patch.object(sv, "close_maps_page") as close, \
                patch.object(sv, "_capture_street_views", side_effect=sv.GoogleMapsLimitedError("受限视图")):
            result = sv.capture_address_main("address")
        self.assertEqual(result["status"], "suspect")
        self.assertIn("访问失败", result["message"])
        self.assertEqual(result["screenshot"], "")
        close.assert_called_once_with(self.page)
