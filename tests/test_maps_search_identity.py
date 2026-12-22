"""Maps 同名结果选择仅使用当前卡片地址和独立坐标，无网络请求。"""
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import streetview as sv


class MapsSearchIdentityTests(unittest.TestCase):
    address = "477 Shoup Ave, Idaho Falls ID 83402"
    curb = (43.4928889, -112.0392293)
    pin = (43.4929616, -112.0394301)

    def setUp(self):
        self.page = Mock()
        self.goto = self.enterContext(patch.object(sv, "_goto_retry"))
        self.enterContext(patch.object(sv, "_google_throttle"))
        self.enterContext(patch.object(sv, "_google_blocked", return_value=False))
        self.enterContext(patch.object(sv, "stop_requested", return_value=False))
        self.goto.side_effect = lambda page, url, **kwargs: setattr(page, "url", self.final_url())

    def item(self, name="near", point=None, street="477 Shoup Ave", city="Idaho Falls, ID 83402"):
        point = point or self.pin
        return {"url": "https://www.google.com/maps/place/" + street.replace(" ", "+")
                + f"/data=!4m7!1s{name}!8m2!3d{point[0]}!4d{point[1]}?hl=en",
                "title": street, "text": f"{street}\nNo reviews\n{city}\nDirections"}

    def final_url(self, point=None, street="477 Shoup Ave"):
        point = point or self.pin
        return ("https://www.google.com/maps/place/" + street.replace(" ", "+")
                + f",+Idaho+Falls,+ID+83402/data=!4m6!1snear!8m2!3d{point[0]}!4d{point[1]}")

    def select(self, items):
        self.page.evaluate.return_value = items
        return sv._open_search_place(self.page, self.address, self.curb)

    def test_unique_nearby_same_address_selected_instead_of_first_far_result(self):
        near = self.item()
        self.assertEqual(self.select([self.item("far", (43.495585, -112.062576)), near, near]), self.pin)
        self.assertEqual(self.goto.call_args.args[1], near["url"])

    def test_use_documented_place_id_when_it_is_present_in_the_result_link(self):
        item = self.item()
        item["url"] = item["url"].replace("?hl=en", "!19sChIJ_near?hl=en")
        self.assertEqual(self.select([item]), self.pin)
        requested = self.goto.call_args.args[1]
        self.assertIn("/maps/search/?api=1", requested)
        self.assertIn("query_place_id=ChIJ_near", requested)
        self.assertIn("query=477+Shoup+Ave", requested)

    def test_open_address_keeps_the_already_verified_pin(self):
        self.goto.side_effect = lambda page, url, **kwargs: setattr(page, "url", "/maps/search/?query=address")
        self.page.wait_for_url.side_effect = AssertionError("不得再次等待并覆盖已核实坐标")
        self.page.evaluate.return_value = "Google Maps"
        preview = self.page.locator.return_value.first.locator.return_value.first
        preview.get_attribute.return_value = "https://example.test/?panoid=" + "a" * 22
        camera = (43.4932123, -112.0393015, 200, "a" * 22)
        with patch.object(sv, "_geocode", return_value=self.curb), \
                patch.object(sv, "_open_search_place", return_value=self.pin), \
                patch.object(sv, "_view_near", return_value=camera):
            result = sv._open_address_view(self.page, self.address)
        self.assertEqual(result[4], self.pin)
        self.page.wait_for_url.assert_not_called()

    def test_late_limited_after_place_navigation_stops_before_wait_or_preview(self):
        limited = False

        def navigate(page, url, **kwargs):
            nonlocal limited
            page.url = self.final_url()
            limited = True

        self.goto.side_effect = navigate
        self.page.evaluate.side_effect = lambda script: (
            [self.item()] if "querySelectorAll" in script else
            "limited view of Google Maps" if limited else "Google Maps")
        with self.assertRaises(sv.GoogleMapsLimitedError):
            sv._open_search_place(self.page, self.address, self.curb)
        self.page.wait_for_url.assert_not_called()
        self.page.locator.assert_not_called()

    def test_distinct_nearby_matches_are_not_guessed(self):
        self.assertIsNone(self.select([self.item(), self.item("second", (43.4931, -112.0394))]))
        self.goto.assert_not_called()

    def test_missing_coordinates_remain_ambiguous(self):
        missing = self.item("missing")
        missing["url"] = "https://www.google.com/maps/place/477+Shoup+Ave/data=!1smissing"
        self.assertIsNone(self.select([self.item(), missing]))
        self.goto.assert_not_called()

    def test_other_city_street_number_direction_zip_or_origin_are_rejected(self):
        invalid = [self.item(city="Boise, ID 83402"), self.item(city="Idaho Falls, ID 83401"),
                   self.item(street="479 Shoup Ave"), self.item(street="477 S Shoup Ave"),
                   dict(self.item(), url=self.item()["url"].replace("www.google.com/", "www.google.com.evil/"))]
        for item in invalid:
            with self.subTest(item=item):
                self.assertIsNone(self.select([item]))
        self.goto.assert_not_called()

    def test_redirect_to_far_or_different_address_is_rejected(self):
        for url in [self.final_url((43.495585, -112.062576)), self.final_url(street="479 Shoup Ave")]:
            with self.subTest(url=url):
                self.goto.side_effect = lambda page, requested, **kwargs: setattr(page, "url", url)
                with self.assertRaisesRegex(RuntimeError, "跳转后不一致"):
                    self.select([self.item()])

    def test_stop_and_captcha_never_navigate(self):
        for name in ("stop_requested", "_google_blocked"):
            with patch.object(sv, name, return_value=True):
                self.assertIsNone(self.select([self.item()]))
        self.goto.assert_not_called()
