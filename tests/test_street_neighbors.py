"""Bounded neighboring-panorama capture, entirely fake navigation and images."""
import math
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from server.steps import streetview as sv


class NeighborGeometryTests(unittest.TestCase):
    def setUp(self):
        self.front = (35, -118, 0, "original")
        self.pin = (35.0005, -118)
        self.west = (35, -118 - 30 / (111320 * math.cos(math.radians(35))), 0, "west")
        self.enterContext(patch.object(sv, "stop_requested", return_value=False))

    def test_new_nearby_panorama_is_reaimed_at_same_pin(self):
        with patch.object(sv, "_view_near", return_value=self.west) as lookup:
            result = sv._neighbor_view(Mock(), self.front, self.pin, -1)
        self.assertEqual(result[:2], self.west[:2])
        self.assertEqual(result[3], "west")
        self.assertAlmostEqual(result[2], sv._bearing(*result[:2], *self.pin))
        self.assertLess(sv._metres(lookup.call_args.args[1], self.west), .01)

    def test_same_distant_or_wrong_direction_panorama_is_rejected(self):
        for view in (self.front, (35.01, -118, 0, "far"),
                     (35, -118 + 30 / (111320 * math.cos(math.radians(35))), 0, "east")):
            with self.subTest(view=view), patch.object(sv, "_view_near", return_value=view):
                self.assertIsNone(sv._neighbor_view(Mock(), self.front, self.pin, -1))

    def test_no_target_pin_never_navigates(self):
        with patch.object(sv, "_view_near") as lookup:
            self.assertIsNone(sv._neighbor_view(Mock(), self.front, None, -1))
            lookup.assert_not_called()


class NeighborCaptureTests(unittest.TestCase):
    def setUp(self):
        self.page = Mock()
        self.cameras = []
        self.lookup = self.enterContext(patch.object(sv, "_neighbor_view", side_effect=[
            (35, -118.0003, 333, "west"), (35, -117.9997, 27, "east")]))
        self.enterContext(patch.multiple(sv,
            _open_address_view=Mock(return_value=(35, -118, 0, "original", (35.0005, -118))),
            _google_throttle=Mock(), stop_requested=lambda: False,
            _google_blocked=lambda p: False, _google_limited=lambda p: False,
            _goto_retry=self.navigate, shot=lambda p, tag: tag,
            _capture_checkpoint=Mock(), _crop_clean=lambda p: p,
            _usable_street_image=lambda p: True))

    def navigate(self, page, url, **kwargs):
        q = parse_qs(urlsplit(url).query)
        lat, lon = q["viewpoint"][0].split(",")
        heading, pano = int(q["heading"][0]), q["pano"][0]
        self.cameras.append((lat, lon, heading, pano))
        page.url = f"/@{lat},{lon},3a,90y,{heading}h,96t/data=!1s{pano}!2e0!6s"

    def capture(self):
        return sv._capture_street_views(self.page, "address", "r3104", max_views=6)

    def test_two_new_points_each_have_three_verified_headings(self):
        self.assertEqual(len(self.capture()), 6)
        self.assertEqual([c[2:] for c in self.cameras],
                         [(333, "west"), (298, "west"), (8, "west"),
                          (27, "east"), (352, "east"), (62, "east")])
        self.assertEqual(self.lookup.call_count, 2)

    def test_no_neighbor_never_falls_back_to_original_point(self):
        self.lookup.side_effect = [None, None]
        self.assertEqual(self.capture(), [])
        self.assertFalse(self.cameras)

    def test_same_neighbor_is_not_captured_twice(self):
        self.lookup.side_effect = [(35, -118.0003, 0, "west")] * 2
        self.assertEqual(len(self.capture()), 3)
        self.assertEqual({c[3] for c in self.cameras}, {"west"})

    def test_limited_second_lookup_preserves_first_point_and_stops(self):
        self.lookup.side_effect = [(35, -118.0003, 0, "west"), sv.GoogleMapsLimitedError()]
        with patch.object(sv, "_mark_restricted") as restricted:
            self.assertEqual(len(self.capture()), 3)
            restricted.assert_called_once()
        self.assertEqual({c[3] for c in self.cameras}, {"west"})
