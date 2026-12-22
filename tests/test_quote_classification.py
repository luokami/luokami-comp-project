"""Offline evidence for the CBRE Mesa failure and cross-source quote labels."""
import unittest

import tests
from server.quote_review import quote_review_reason


class QuoteReviewTests(unittest.TestCase):
    def test_mesa_missing_period_and_range(self):
        for card, detail, expected in (
            ("$25/sqft", "$25/sqft\nTwo reserved customer parking spaces near entrance @ $45/space\n"
                         "Lease Rate\n$25/sqft", "计价周期"),
            ("$15.50 - $16.50\nParking: 4/1,000 SF",
             "Lease Rate\n$15.50 - $16.50", "报价区间"),
            ("$25–$30/SF/YR", "", "报价区间"),
            ("", "Rent: $25/SF/YR", "对应面积"),
            ("From $1,350/MO", "", "上限或下限"),
        ):
            with self.subTest(card=card, detail=detail):
                note = quote_review_reason({"raw_price": card}, {"raw_price": detail}, True)
                self.assertIn(expected, note)
                self.assertNotRegex(note, "未披露|面议|未抓到")

    def test_non_rent_dollars_do_not_override_undisclosed(self):
        for text in ("$14,966,955\n• Sale Price: $14,966,955 ($279/SF)\nLease Rate\nTriple Net (NNN)",
                     "Apple opened a $2B global command center there in 2018.",
                     "Parking $45/space", "Parking\n$100/MO", "CAM $1/SF/YR", "Sale Price\n$279/SF",
                     "Price upon request", "Deposit $200", "Lease Rate\nTriple Net (NNN)"):
            with self.subTest(text=text):
                self.assertIn("未披露", quote_review_reason({}, {"raw_price": text}, True))

    def test_mesa_card_amount_is_a_sale_price(self):
        card = {"raw_price": "$14,966,955"}
        detail = {"raw_price": "$14,966,955\n• Sale Price: $14,966,955 ($279/SF)\nLease Rate"}
        self.assertIn("未披露", quote_review_reason(card, detail, True))

    def test_missing_evidence_is_not_explicit_non_disclosure(self):
        self.assertIn("未抓到", quote_review_reason({}, {}, False))
