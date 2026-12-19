"""纯办公及同址商户复核，模拟搜索和图像模型，全程不访问网络。"""
import os
import unittest
from unittest.mock import patch

from server.steps import business_check as bc, serper_enrich, streetview


ADDRESS = "123 W Main St Ste 400, Madison, WI 53703"


def comparison(**fields):
    report = dict(view=1, scope="target", use="office", confidence=0.96,
                  entry="统一办公入口和楼层导视", ground="首层整排封闭办公室窗格", sign="")
    report.update(fields)
    return dict(conclusion="pass", valid_views=[1], best_view=1, business=report)


class BusinessTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, BUSINESS_SERPER_ENABLED="0"))
        self.search = self.enterContext(patch.object(serper_enrich, "_post_search"))

    def test_office_requires_positive_evidence_even_if_search_empty(self):
        self.assertEqual(bc.assess(ADDRESS, comparison())["status"], "pass")
        self.search.assert_not_called()
        os.environ["BUSINESS_SERPER_ENABLED"] = "1"
        self.search.return_value = {"organic": []}, 200
        for fields in [dict(view=True), dict(view=2), dict(confidence=.7), dict(entry=""),
                       dict(ground="未发现明显首层商铺"), dict(sign="Counseling"),
                       dict(ground="首层开放式临街咖啡店铺"),
                       dict(use="unknown"), dict(scope="neighbor")]:
            with self.subTest(fields=fields):
                self.assertEqual(bc.assess(ADDRESS, comparison(**fields))["status"], "suspect")
        self.search.assert_not_called()
        self.assertEqual(bc.assess(ADDRESS, comparison())["search"], "no_match")
        self.search.assert_called_once()

    def test_same_building_service_only(self):
        for name in ("Green Counseling", "West Dental", "Neighborhood Coffee"):
            result = comparison(use="service", sign=name, ground="首层独立店铺入口营业牌")
            self.assertEqual(bc.assess(ADDRESS, result)["status"], "fail")
            result["business"]["scope"] = "neighbor"
            self.assertEqual(bc.assess(ADDRESS, result)["status"], "suspect")
        self.assertEqual(bc.assess(ADDRESS, comparison(use="service", sign=""))["status"], "suspect")
        self.assertEqual(bc.assess(ADDRESS, comparison(use="service", sign="看不清"))["status"], "suspect")

    def test_contradictory_classification_does_not_pass_or_reject(self):
        for ground in ("首层是牙科和药房", "首层有律所接待处", "入口是健身中心",
                       "Dental care and pharmacy", "Law Offices", "Yoga and pilates"):
            with self.subTest(ground=ground):
                self.assertEqual(bc.assess(ADDRESS, comparison(ground=ground))["status"], "suspect")
        for sign, ground in [("招租", "首层独立店铺入口营业牌"), ("ABC Inc.", "未发现对外营业证据"),
                             ("ABC Inc.", "首层有顾客入口"), ("Dental", "未发现对外营业证据"),
                             ("Therapy", "首层整排封闭办公室窗格"), ("Gym for rent", "Fitness center")]:
            with self.subTest(sign=sign, ground=ground):
                result = comparison(use="service", sign=sign, ground=ground)
                self.assertEqual(bc.assess(ADDRESS, result)["status"], "suspect")
        self.search.assert_not_called()

    def test_success_http_error_payload_cannot_count_as_empty_search(self):
        os.environ["BUSINESS_SERPER_ENABLED"] = "1"
        for fields in [dict(error="quota", success=False), dict(success=False), dict(statusCode=429)]:
            with self.subTest(fields=fields):
                self.search.return_value = {"organic": [], **fields}, 200
                result = bc.assess(ADDRESS, comparison())
                self.assertEqual((result["status"], result["search"]), ("suspect", "unavailable"))

    def test_address_service_match_does_not_use_nearby_buildings(self):
        os.environ["BUSINESS_SERPER_ENABLED"] = "1"
        for location, status in [
            ("123 West Main Street Suite 1, Madison, WI 53703", "suspect"),
            ("123 W Main St, Madison, WI", "suspect"),
            ("1123 W Main St, Madison, WI 53703", "pass"),
            ("123 W Main St, Madison, WI 53704", "pass"),
            ("123 E Main St, Madison, WI 53703", "pass"),
            ("123 W Main St, Madison, IN", "pass"),
            ("123 W Main St, Ashton, WI", "pass"),
            ("Formerly 123 W Main St, Madison, WI", "pass"),
        ]:
            with self.subTest(location=location):
                self.search.return_value = {"organic": [{"title": "Counseling center", "snippet": location}]}, 200
                self.assertEqual(bc.assess(ADDRESS, comparison())["status"], status)
        self.search.return_value = {"organic": [], "places": [
            {"title": "Dental center", "address": "123 W Main St, Madison, WI"}]}, 200
        self.assertEqual(bc.assess(ADDRESS, comparison())["status"], "suspect")

    def test_search_unavailable_does_not_pass_or_disclose_raw_errors(self):
        os.environ["BUSINESS_SERPER_ENABLED"] = "1"
        self.search.side_effect = RuntimeError("private")
        result = bc.assess(ADDRESS, comparison())
        self.assertEqual(result["status"], "suspect")
        self.assertNotIn("private", str(result))

    def test_streetview_gate_including_missing_original(self):
        self.enterContext(patch.object(streetview, "read_with_recovery", return_value=["view"]))
        self.enterContext(patch.object(streetview, "dedupe_photos", side_effect=lambda paths: paths))
        self.enterContext(patch.object(streetview, "_select_views", return_value=(["view"], [])))
        vision = self.enterContext(patch.object(streetview.deepseek_client, "compare_images"))
        for result, expected in [(comparison(), "pass"),
                                 (comparison(use="service", sign="Therapy", ground="首层有顾客入口"), "fail"),
                                 (dict(conclusion="pass", valid_views=[1]), "suspect")]:
            vision.return_value = result
            got = streetview.check_street_view(ADDRESS, photos=["original"], check_business=True)
            self.assertEqual(got["status"], expected)
            self.assertEqual(got["business"]["status"], expected)
        got = streetview.check_street_view(ADDRESS, photos=[], check_business=True)
        self.assertEqual(got["status"], "suspect")
        self.assertIn("缺少挂牌原图", got["business"]["reason"])
