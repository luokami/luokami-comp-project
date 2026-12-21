"""纯办公及同址商户复核，模拟搜索和图像模型，全程不访问网络。"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests  # Initialize the isolated store even with unittest discover -s tests.
from server.steps import business_check as bc, serper_enrich, streetview


ADDRESS = "123 W Main St Ste 400, Madison, WI 53703"

# 实测返回。模型将办公楼门廊上的保险公司名称单独判为 service。
OFFICE_SIGN_COMPARISON = {
    "business": {
        "view": 1, "scope": "target", "use": "service",
        "entry": "正门位于中央白色门廊内，双开玻璃门，门廊由四根白色圆柱支撑",
        "ground": "首层为浅色砖墙，中央入口两侧各有带黑色百叶窗的窗户，入口上方有白色三角山花，山花内写有“FIRST ASSOCIATED INSURANCE AGENCIES”",
        "sign": "FIRST ASSOCIATED INSURANCE AGENCIES", "visibility_limited": False, "confidence": 0.95,
    },
    "source_checks": [
        {"photo": 1, "scene": "facade", "subject": "浅色砖砌两层办公楼正面，中央白色门廊及三角山花招牌"},
        {"photo": 2, "scene": "indoor", "subject": "室内卫生间，可见马桶、洗手台和窗户"},
        {"photo": 3, "scene": "indoor", "subject": "室内走廊，可见地毯、门和窗户"}],
    "view_checks": [
        {"view": 1, "scene": "facade", "source": [1], "number": "",
         "feature": "浅色砖墙、中央白色三角山花门廊、四根白色圆柱、黑色百叶窗、二层窗户排列"},
        {"view": 2, "scene": "facade", "source": [1], "number": "",
         "feature": "从左侧可见浅色砖墙、中央白色门廊、黑色百叶窗及屋顶轮廓"},
        {"view": 3, "scene": "blocked", "source": [], "number": "",
         "feature": "主体建筑被树木严重遮挡，仅见局部墙面和屋顶"}],
    "conclusion": "pass", "best_view": 1, "valid_views": [1, 2], "source_exteriors": [1],
    "visible_number": "", "source_numbers": [], "confidence": 0.95,
    "reason": "街景1和2清晰显示与房源照片1相同的浅色砖墙、中央白色三角山花门廊及黑色百叶窗，可确认同一建筑。",
    "matched_features": ["浅色砖砌外墙", "中央白色三角山花门廊及四根白色圆柱", "黑色百叶窗及窗户排列", "二层窗户布局"],
    "key_differences": ["街景为冬季雪景，房源照片为夏季，树木和车辆不同属正常季节差异"],
}


def company_comparison(**fields):
    return dict(OFFICE_SIGN_COMPARISON, business={**OFFICE_SIGN_COMPARISON["business"], **fields})


def comparison(**fields):
    report = dict(view=1, scope="target", use="office", confidence=0.96,
                  entry="统一办公入口和楼层导视", ground="首层整排封闭办公室窗格", sign="")
    report.update(fields)
    return dict(conclusion="pass", valid_views=[1], best_view=1, business=report)


def limited_comparison(**fields):
    report = dict(use="unknown", visibility_limited=True, confidence=0.65,
                  entry="统一玻璃办公入口", ground="树木遮挡部分首层窗格")
    return comparison(**{**report, **fields})


class BusinessTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, BUSINESS_SERPER_ENABLED="0"))
        self.search = self.enterContext(patch.object(serper_enrich, "_post_search"))

    def test_live_insurance_sign_keeps_warning(self):
        self.assertEqual(bc.assess(ADDRESS, OFFICE_SIGN_COMPARISON)["status"], "pass")
        for sign in (OFFICE_SIGN_COMPARISON["business"]["sign"], "Lakeview Engineering",
                     "Cooper Accounting", "Barton Consulting", "Hillside Insurance Agency",
                     "Lakeview Engineering LLC"):
            with self.subTest(sign=sign):
                result = company_comparison()
                report = result["business"]
                report["ground"] = report["ground"].replace(report["sign"], sign)
                report["sign"] = sign
                got = bc.assess(ADDRESS, result, office_verified=True)
                self.assertEqual((got["status"], got["coverage"]), ("pass", "company_sign_only"))
                self.assertIn("未完全核实", got["warning"])
                self.assertIn(got["warning"], got["reason"])
        self.search.assert_not_called()

    def test_company_sign_alone_does_not_override_image_matching(self):
        for fields in [dict(scope="neighbor"), dict(view=3), dict(use="other"), dict(confidence=.89),
                       dict(sign="Different Insurance Agency"), dict(entry="招牌模糊无法辨认"),
                       dict(entry=None), dict(entry="未看到办公入口"),
                       dict(ground="此处没有 " + OFFICE_SIGN_COMPARISON["business"]["sign"]),
                       dict(sign="Lakeview Engineering", entry="玻璃门上写着 Lakeview", ground="Engineering"),
                       dict(sign="Acme Engineering", entry="", ground="Acme Engineering office"),
                       dict(ground="首层有窗格，招牌看不清"),
                       dict(sign="Unknown Consulting", ground="门廊标牌写有 Unknown Consulting")]:
            with self.subTest(fields=fields):
                got = bc.assess(ADDRESS, company_comparison(**fields), office_verified=True)
                self.assertEqual(got["status"], "pass", got)
        for sign in ("ENGINEERING", "INSURANCE AGENCY", "Engineering Auto Repair", "Car Rental Consulting"):
            with self.subTest(sign=sign):
                result = company_comparison(sign=sign, ground=f"首层连续办公窗格、玻璃门上标有 {sign}")
                self.assertEqual(bc.assess(ADDRESS, result, office_verified=True)["status"], "pass")
        for conclusion in ("suspect", "reject"):
            result = dict(OFFICE_SIGN_COMPARISON, conclusion=conclusion)
            self.assertNotEqual(bc.assess(ADDRESS, result, office_verified=True)["status"], "pass")

    def test_customer_access_or_other_matched_view_overrides_ordinary_company_name(self):
        for detail in ("牙科诊所", "律师事务所", "餐厅", "门上写有 OPEN", "walk-in welcome",
                       "顾客入口", "营业时间 9:00–17:00", "client reception", "HOURS: MON-FRI 9AM TO 5PM",
                       "Reception this way", "客户接待处", "首层有独立客户通道", "供客户预约办理", "营业厅",
                       "门口有接待标识，欢迎到店办理业务", "对外接待", "有顾客专用通道",
                       "Customer check-in desk", "Customer service counter"):
            for location in ("entry", "ground", "second matched view"):
                with self.subTest(detail=detail, location=location):
                    result = company_comparison()
                    if location in ("entry", "ground"):
                        result["business"][location] += "，" + detail
                    else:
                        first, second, third = result["view_checks"]
                        result["view_checks"] = [first, dict(second, feature=second["feature"] + "，" + detail), third]
                    got = bc.assess(ADDRESS, result, office_verified=True)
                    self.assertNotEqual(got["coverage"] if got["status"] == "pass" else got["status"], "company_sign_only")
        sign = "Lakeview Engineering OPEN"
        result = company_comparison(sign=sign, ground=f"首层办公窗格、门廊标识 {sign}")
        self.assertIn("warning", bc.assess(ADDRESS, result, office_verified=True))

    def test_office_sign_does_not_waive_same_address_search(self):
        for response, expected in [(({}, 503), "unavailable"),
                                   (({"organic": [{"title": "West Dental", "address": ADDRESS}]}, 200),
                                    "possible_service")]:
            with self.subTest(expected=expected):
                self.search.return_value = response
                got = bc.assess(ADDRESS, OFFICE_SIGN_COMPARISON, office_verified=True, search_enabled=True)
                self.assertEqual((got["status"], got["search"]), ("pass", expected))

    def test_only_explicit_office_listing_can_relax_visibility(self):
        terms = dict(office_status="office", use_type="Private Office", conflicts=[])
        self.assertTrue(bc.office_listing_verified(terms))
        for label in ("Office Condo", "General Office", "Professional Office Space",
                      "Medical Office", "Dental Office", "Counseling Office",
                      "Physician Office", "Veterinary Office", "Church Office"):
            self.assertTrue(bc.office_listing_verified(dict(terms, use_type=label)), label)
        self.assertTrue(bc.office_listing_verified(dict(terms=terms, conflicts=[])))
        for case in [{}, dict(terms={}), dict(terms=terms, conflicts=["套间租金冲突"]),
                     dict(terms, conflicts=["用途冲突"]), dict(terms, office_status="review"),
                     *(dict(terms, use_type=label) for label in (
                         "", "Office / Retail", "Warehouse", "Virtual Office", "Non-Office", "Not Office"))]:
            with self.subTest(case=case):
                self.assertFalse(bc.office_listing_verified(case))

    def test_limited_view_preserves_qualification_without_claiming_pure_office(self):
        for fields in [{}, dict(use="office", confidence=.96),
                       dict(entry="入口被树遮挡", ground="首层有连续办公窗格"),
                       dict(entry="", ground="首层部分被树遮挡，未见商铺"),
                       dict(ground="Partially obscured. No sign of a retail store."),
                       dict(ground="树木遮挡部分咖啡色窗框，未发现明显商铺")]:
            with self.subTest(fields=fields):
                result = limited_comparison(**fields)
                self.assertEqual(bc.assess(ADDRESS, result)["coverage"], "partial")
                got = bc.assess(ADDRESS, result, office_verified=True)
                self.assertEqual(got["status"], "pass", got)
                self.assertEqual(got["coverage"], "partial")
                self.assertIn("未完全核实", got["warning"])
                self.assertIn("未完全核实", got["reason"])
                self.assertNotIn("纯办公", got["reason"])
        self.search.assert_not_called()

    def test_limited_view_remains_partial_without_listing(self):
        result = comparison(visibility_limited=True, ground="首层左右仅可见部分办公室窗格")
        self.assertEqual(bc.assess(ADDRESS, result)["coverage"], "partial")
        self.assertEqual(bc.assess(ADDRESS, comparison(visibility_limited="true"),
                                   office_verified=True)["coverage"], "partial")
        got = bc.assess(ADDRESS, result, office_verified=True)
        self.assertEqual((got["status"], got["coverage"]), ("pass", "partial"))

    def test_incomplete_business_report_cannot_override_matched_building(self):
        for fields in [dict(view=True), dict(view=2), dict(scope="neighbor"), dict(scope="unknown"),
                       dict(confidence=True), dict(confidence=-.1), dict(confidence=1.1),
                       dict(visibility_limited=False), dict(visibility_limited="true"),
                       dict(use="service"), dict(use="other"), dict(entry="", ground="")]:
            with self.subTest(fields=fields):
                got = bc.assess(ADDRESS, limited_comparison(**fields), office_verified=True)
                self.assertEqual(got["status"], "pass", got)
        for key in ("sign", "confidence", "visibility_limited", "ground", "entry"):
            result = limited_comparison()
            del result["business"][key]
            with self.subTest(missing=key):
                self.assertIn("warning", bc.assess(ADDRESS, result, office_verified=True))
        self.assertEqual(bc.assess(ADDRESS, dict(limited_comparison(), business={}))["coverage"], "partial")
        for overrides in [dict(conclusion="suspect"), dict(conclusion="reject"),
                          dict(valid_views=[])]:
            result = dict(limited_comparison(), **overrides)
            with self.subTest(overrides=overrides):
                self.assertNotEqual(bc.assess(ADDRESS, result, office_verified=True)["status"], "pass")
        self.search.assert_not_called()

    def test_visibility_warns_for_uncertain_business_or_mixed_use_signals(self):
        for fields in [dict(sign="West Dental"), dict(ground="首层遮挡，右侧疑似药房"),
                       dict(entry="商铺有顾客入口"), dict(ground="首层部分遮挡，另一侧为住宅"),
                       dict(ground="Partly obscured, possible retail storefront"),
                       dict(ground="首层树木遮挡，但右侧有Dental字样"), dict(entry="门口有Coffee招牌"),
                       dict(ground="首层右侧有便利店"), dict(ground="首层左侧为超市"),
                       dict(ground="疑似有商户"), dict(ground="营业门面"),
                       dict(ground="首层似有商店"), dict(ground="东侧餐馆"),
                       dict(entry="商户入口"), dict(ground="右侧汽车维修门面"),
                       dict(ground="入口旧招牌看不清"), dict(entry="招牌无法辨认"),
                       dict(entry="Possible storefront"), dict(ground="办公和仓储混用"),
                       dict(ground="未见商铺，但右侧有诊所"),
                       dict(ground="No retail, dental clinic on right"),
                       dict(ground="统一办公窗格" * 25 + "右侧有牙科诊所")]:
            with self.subTest(fields=fields):
                result = limited_comparison(**fields)
                self.assertIn("warning", bc.assess(ADDRESS, result, office_verified=True))
        service = limited_comparison(use="service", confidence=.97, sign="West Dental",
                                     ground="首层牙科有独立顾客入口")
        self.assertEqual(bc.assess(ADDRESS, service, office_verified=True)["status"], "fail")
        self.search.assert_not_called()

    def test_other_matched_view_can_reveal_service_behind_trees(self):
        result = limited_comparison(confidence=.98)
        result["view_checks"] = [
            dict(view=1, scene="facade", source=[1], feature="入口玻璃门上方是三角山墙"),
            dict(view=2, scene="facade", source=[1], feature="首层可见临街咖啡店门面和营业牌")]
        result["valid_views"] = [1, 2]
        self.assertNotEqual(bc.assess(ADDRESS, result, office_verified=True)["status"], "pass")
        result["valid_views"] = [1]
        self.assertEqual(bc.assess(ADDRESS, result, office_verified=True)["status"], "pass")

    def test_display_dedupe_cannot_drop_a_matched_views_service_evidence(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        views = [str(folder / f"r1_maps_review_{i}.png") for i in (1, 2)]
        for path in views:
            Path(path).touch()
        result = dict(limited_comparison(confidence=.98), valid_views=[1, 2], matched_views=[1], view_checks=[
            dict(view=1, scene="facade", source=[1], feature="主入口玻璃门上方是三角山墙"),
            dict(view=2, scene="facade", source=[1], feature="首层可见临街咖啡店门面和营业牌")])
        self.enterContext(patch.object(streetview, "read_with_recovery", return_value=views))
        self.enterContext(patch.object(streetview.deepseek_client, "compare_images", return_value=result))
        # 即使展示最终只保存一个角度，也不能丢掉另一个已匹配视角的经营冲突。
        original_select = streetview._select_views
        self.enterContext(patch.object(streetview, "_select_views",
            side_effect=lambda shots, indices: original_select(shots, indices[:1])))
        got = streetview.check_street_view(ADDRESS, photos=["original"], check_business=True,
                                          office_verified=True)
        self.assertEqual(got["detail"]["valid_views"], [1])
        self.assertIn("_photo_sv_ok_1", got["screenshot"])
        self.assertEqual(got["extra_shots"], [views[1]])
        self.assertEqual(got["business"]["status"], "fail")
        self.assertNotEqual(got["status"], "pass")
        self.search.assert_not_called()

    def test_matched_but_unavailable_view_cannot_supply_positive_office_evidence(self):
        result = dict(limited_comparison(view=2), valid_views=[1], matched_views=[1, 2])
        got = bc.assess(ADDRESS, result, office_verified=True, matched_views=[1, 2])
        self.assertEqual(got["coverage"], "partial")

    def test_limited_view_still_respects_enabled_search(self):
        for response, expected in [(({}, 503), "unavailable"),
                                   (({"organic": [{"title": "West Dental", "address": ADDRESS}]}, 200),
                                    "possible_service")]:
            with self.subTest(expected=expected):
                self.search.return_value = response
                got = bc.assess(ADDRESS, limited_comparison(), office_verified=True, search_enabled=True)
                self.assertEqual((got["status"], got["search"]), ("pass", expected))

    def test_empty_search_does_not_change_ambiguous_service_evidence(self):
        self.assertEqual(bc.assess(ADDRESS, comparison())["status"], "pass")
        self.search.assert_not_called()
        os.environ["BUSINESS_SERPER_ENABLED"] = "1"
        self.search.return_value = {"organic": []}, 200
        for fields in [dict(view=True), dict(view=2), dict(confidence=.7), dict(entry=""),
                       dict(ground="未发现明显首层商铺"), dict(sign="Counseling"),
                       dict(ground="首层疑似临街咖啡店铺"),
                       dict(use="unknown"), dict(scope="neighbor")]:
            with self.subTest(fields=fields):
                self.assertEqual(bc.assess(ADDRESS, comparison(**fields))["status"], "pass")
        self.search.reset_mock()
        self.assertEqual(bc.assess(ADDRESS, comparison())["search"], "no_match")
        self.search.assert_called_once()

    def test_same_building_service_only(self):
        for name in ("Green Counseling", "West Dental", "Neighborhood Coffee"):
            result = comparison(use="service", sign=name, ground="首层独立店铺入口营业牌")
            self.assertEqual(bc.assess(ADDRESS, result)["status"], "fail")
            result["business"]["scope"] = "neighbor"
            self.assertEqual(bc.assess(ADDRESS, result)["status"], "pass")
        self.assertEqual(bc.assess(ADDRESS, comparison(use="service", sign=""))["status"], "pass")
        self.assertEqual(bc.assess(ADDRESS, comparison(use="service", sign="看不清"))["status"], "pass")

    def test_service_name_only_cannot_reject_building(self):
        for ground in ("首层是牙科和药房", "首层有律所接待处", "入口是健身中心",
                       "Dental care and pharmacy", "Law Offices", "Yoga and pilates"):
            with self.subTest(ground=ground):
                self.assertEqual(bc.assess(ADDRESS, comparison(ground=ground))["status"], "pass")
        for sign, ground in [("招租", "首层入口有招租牌"), ("ABC Inc.", "未发现对外营业证据"),
                             ("ABC Inc.", "首层有顾客入口"), ("Dental", "未发现对外营业证据"),
                             ("Therapy", "首层整排封闭办公室窗格"), ("Gym for rent", "Fitness center")]:
            with self.subTest(sign=sign, ground=ground):
                result = comparison(use="service", sign=sign, ground=ground)
                self.assertEqual(bc.assess(ADDRESS, result)["status"], "pass")
        self.search.assert_not_called()

    def test_http_error_payload_warns_without_blocking(self):
        os.environ["BUSINESS_SERPER_ENABLED"] = "1"
        for fields in [dict(error="quota", success=False), dict(success=False), dict(statusCode=429)]:
            with self.subTest(fields=fields):
                self.search.return_value = {"organic": [], **fields}, 200
                result = bc.assess(ADDRESS, comparison())
                self.assertEqual((result["status"], result["search"]), ("pass", "unavailable"))

    def test_address_service_match_does_not_use_nearby_buildings(self):
        os.environ["BUSINESS_SERPER_ENABLED"] = "1"
        for location, status in [
            ("123 West Main Street Suite 1, Madison, WI 53703", "possible_service"),
            ("123 W Main St, Madison, WI", "possible_service"),
            ("1123 W Main St, Madison, WI 53703", "no_match"),
            ("123 W Main St, Madison, WI 53704", "no_match"),
            ("123 E Main St, Madison, WI 53703", "no_match"),
            ("123 W Main St, Madison, IN", "no_match"),
            ("123 W Main St, Ashton, WI", "no_match"),
            ("Formerly 123 W Main St, Madison, WI", "no_match"),
        ]:
            with self.subTest(location=location):
                self.search.return_value = {"organic": [{"title": "Counseling center", "snippet": location}]}, 200
                self.assertEqual(bc.assess(ADDRESS, comparison())["search"], status)
        self.search.return_value = {"organic": [], "places": [
            {"title": "Dental center", "address": "123 W Main St, Madison, WI"}]}, 200
        self.assertEqual(bc.assess(ADDRESS, comparison())["search"], "possible_service")

    def test_search_unavailable_does_not_block_or_disclose_raw_errors(self):
        os.environ["BUSINESS_SERPER_ENABLED"] = "1"
        self.search.side_effect = RuntimeError("private")
        result = bc.assess(ADDRESS, comparison())
        self.assertEqual(result["status"], "pass")
        self.assertNotIn("private", str(result))

    def test_streetview_gate_including_missing_original(self):
        self.enterContext(patch.object(streetview, "read_with_recovery", return_value=["view"]))
        self.enterContext(patch.object(streetview, "dedupe_photos", side_effect=lambda paths, **kwargs: paths))
        self.enterContext(patch.object(streetview, "_select_views", return_value=(["view"], [])))
        vision = self.enterContext(patch.object(streetview.deepseek_client, "compare_images"))
        for result, expected in [(comparison(), "pass"),
                                 (comparison(use="service", sign="Therapy", ground="首层有顾客入口"), "fail"),
                                 (dict(conclusion="pass", valid_views=[1]), "pass")]:
            vision.return_value = result
            got = streetview.check_street_view(ADDRESS, photos=["original"], check_business=True)
            self.assertEqual(got["status"], expected)
            self.assertEqual(got["business"]["status"], expected)
        self.enterContext(patch.object(streetview.deepseek_client, "pick_best_streetviews", return_value=[]))
        for verified in (False, True):
            got = streetview.check_street_view(ADDRESS, photos=[], check_business=True, office_verified=verified)
            self.assertEqual(got["status"], "suspect")
            self.assertIn("缺少挂牌原图", got["business"]["reason"])
