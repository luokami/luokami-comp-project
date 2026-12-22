"""首层铺面证据与商户线索分别处理；不发起外部请求。"""
import unittest
from unittest.mock import patch

import tests
from server.steps import business_check as bc


class GroundFloorPolicyTests(unittest.TestCase):
    def assess(self, ground, **fields):
        report = dict(view=1, scope="target", use="service", confidence=.97, ground=ground,
                      entry="玻璃双开门", sign="West Dental")
        report.update(fields)
        return bc.assess("100 Main St", dict(conclusion="pass", valid_views=[1], business=report),
                         search_enabled=False)

    def test_ground_storefront_needs_physical_evidence(self):
        for evidence in ("首层临街药店，有玻璃橱窗和顾客入口", "底层银行营业厅", "street level retail storefront"):
            got = self.assess("首层有玻璃窗", ground_storefront="present", storefront_evidence=evidence)
            self.assertEqual(got["status"], "fail", got)
            self.assertEqual(got["storefront_evidence"], evidence.split("，")[0])
        for evidence in ("临街药店招牌归属不明", "疑似牙科店面", "二楼诊所有客户入口", "对街商铺", "普通公司招牌"):
            got = self.assess("首层有玻璃窗", ground_storefront="present", storefront_evidence=evidence)
            self.assertEqual(got["status"], "pass", got)
            self.assertIn("warning", got)

    def test_upper_floor_tenants_and_partial_visibility(self):
        for ground in ("二楼心理咨询有客户入口", "上层律所接待顾客", "首层为办公大堂", "首层被树木遮挡",
                       "没有营业铺面", "No storefronts or shops", "1st floor windows, upstairs cafe"):
            got = self.assess(ground, ground_storefront="unknown")
            self.assertEqual(got["status"], "pass", got)
            self.assertEqual(got["ground_storefront"], "unknown")
            self.assertIn("warning", got)

    def test_independent_floor_clauses_and_scope_of_negation(self):
        for ground in ("首层无临街商铺", "首层无零售商铺", "首层无明显的临街零售商铺，二楼有餐厅",
                       "楼上有诊所，顾客入口在二楼", "二楼有诊所，旁边有咖啡店",
                       "Ground floor has no shops, upstairs cafe", "Upper floor, retail storefront"):
            self.assertEqual(self.assess(ground)["status"], "pass", ground)
        for ground in ("一楼有咖啡店，二楼有诊所", "首层临街便利店有营业标识，楼上办公室",
                       "楼上是办公室，一楼有咖啡店", "首层左侧无临街商铺，右侧为便利店",
                       "Ground floor cafe, upstairs clinic", "Upstairs clinic, street level storefront"):
            self.assertEqual(self.assess(ground)["status"], "fail", ground)

    def test_matched_and_unmatched_views(self):
        other = dict(scene="facade", view=2, feature="一楼有临街零售商铺")
        result = dict(conclusion="pass", valid_views=[1], view_checks=[other], business=dict(
            view=1, scope="target", confidence=.97, ground="办公大堂", sign=""))
        with patch.object(bc, "_search", return_value="possible_service"):
            self.assertEqual(bc.assess("100 Main St", result)["status"], "pass")
            self.assertEqual(bc.assess("100 Main St", result, matched_views=[1, 2])["status"], "fail")
            self.assertEqual(bc.assess("100 Main St", dict(result, valid_views=[]))["status"], "suspect")
