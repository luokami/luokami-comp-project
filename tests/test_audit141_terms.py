"""洛杉矶采集的匿名报价片段，仅检验同套间金额一致性。"""
import unittest

import tests
from server.steps import crexi
from server.terms_quality import assess_terms


class AnnualizedRateTests(unittest.TestCase):
    prices = dict(totalMonthly=350, totalAnnual=4200,
                  perSqftMonthly=5.47, perSqftAnnual=65.64)

    def test_annualized_rounded_monthly_rate_keeps_exact_total(self):
        listing = crexi._candidate_from_item({"leaseDetails": [
            {"spaceName": "Space 1", "rentableSqft": 64, "leaseRate": self.prices}]})
        space, = listing["spaces"]
        self.assertFalse(space.get("term_conflicts"))
        self.assertEqual(assess_terms({}, space)["base_monthly"], 350)
        self.assertIn("$65.64/SF/YR", space["raw_price"])
        self.assertIn("$5.47/SF/MO", space["raw_price"])

    def test_inconsistent_fields_do_not_gain_rounding_allowance(self):
        for size, changes in (
            (65, {}), (64, {"totalAnnual": 4190}), (64, {"perSqftAnnual": 65.65}),
            (64, {"perSqftMonthly": None}),
            (64, {"perSqftMonthly": 5.471, "perSqftAnnual": 65.652}),
            (64, {"totalMonthly": 349, "totalAnnual": 4188}),
            (1700, dict(perSqftMonthly=2, perSqftAnnual=24, totalMonthly=4600, totalAnnual=55200)),
        ):
            with self.subTest(size=size, changes=changes):
                result = crexi._suite_quote(size, dict(self.prices, **changes))
                self.assertTrue(result["term_conflicts"])
                self.assertIsNone(assess_terms({}, dict(result, size=size))["base_monthly"])
