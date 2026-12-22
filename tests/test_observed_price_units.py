"""Offline checks using normalized excerpts of the observed rent fields.

These excerpts exercise unit conversion. They do not establish listing availability.
"""
import unittest

import tests
from server.steps import crexi
from server.terms_quality import assess_terms, monthly_price, raw_quote


class ObservedPriceUnitsTests(unittest.TestCase):
    def test_mall_base_and_total_rate_keep_distinct_meanings(self):
        row = (
            "Available Space 1\n$12/SF/YR\n1,150 SqFt\n"
            "Space / Unit\nAvailable Space 1\nRentable SqFt\n1,150\n"
            "Rate (Per SqFt/YR)\n$12/SF/YR\n"
            "Total Monthly Rent\n$1,438\n"
            "Total Rate (Per SqFt/YR)\n$15/SF/YR\n"
            "Parking\nNNN\nCAM (Per SqFt/YR)\n$3/SF/YR"
        )
        space, = crexi._spaces_from_rows([row])
        self.assertEqual(space["monthly"], 1150)
        self.assertEqual(space["quoted_total_monthly"], 1438)
        self.assertEqual(space["total_rate"], "$15/SF/YR")
        self.assertFalse(space.get("term_conflicts"))
        self.assertEqual(assess_terms({}, space)["base_monthly"], 1150)
        fees = assess_terms({}, space)["fees"]
        self.assertEqual(next(f["monthly"] for f in fees if f["kind"] == "CAM"), 287.5)

    def test_labeled_fee_units_bind_only_to_their_own_value(self):
        for label, value, expected in (("YR", "$3/SF/YR", 287.5),
                                       ("MO", "$0.25/SF/MO", 287.5),
                                       ("YR", "$3", 287.5),
                                       ("YR", "$3/SF/MO", None),
                                       ("YR", "$3/MO", None)):
            with self.subTest(label=label, value=value):
                space = dict(rate="$12/SF/YR", size="1150",
                             raw_price=f"$12/SF/YR\nCAM (Per SqFt/{label})\n{value}")
                terms = assess_terms({}, space)
                self.assertEqual(terms["base_monthly"], 1150)
                self.assertEqual(terms["fees"][0]["monthly"], expected)
        space = dict(rate="$12/SF/YR", size="1150",
                     raw_price="$12/SF/YR\nCAM (Per SqFt/YR)\nNNN\n$3/SF/YR")
        self.assertIsNone(assess_terms({}, space)["fees"][0]["monthly"])

    def test_repeated_cleaning_does_not_borrow_later_rent_for_unknown_cam(self):
        for missing in ("N/A", "Not specified", "Undisclosed"):
            row = ("Space 1\n$12/SF/YR\n1,150 SqFt\nSpace / Unit\nSpace 1\n"
                   f"Rentable SqFt\n1,150\nCAM (Per SqFt/YR)\n{missing}\n"
                   "Rate (Per SqFt/YR)\n$12/SF/YR")
            with self.subTest(missing=missing):
                space, = crexi._spaces_from_rows([row])
                self.assertEqual(raw_quote(space["raw_price"]), space["raw_price"])
                terms = assess_terms({}, space)
                self.assertIsNone(terms["fees"][0]["monthly"])
                self.assertEqual(terms["known_monthly"], 1150)
                self.assertEqual(terms["confidence"], "review")

    def test_observed_350_per_sf_is_never_guessed_to_be_total_rent(self):
        row = "Space 11 Upper\n$350/SF/MO\n120 SqFt\nRate (Per SqFt/MO)\n$350/SF/MO"
        space, = crexi._spaces_from_rows([row])
        self.assertEqual(space["rate"], "$350/SF/MO")
        self.assertIsNone(space["monthly"])
        self.assertTrue(space["price_uncertain"])
        self.assertIsNone(assess_terms({}, space)["base_monthly"])

    def test_explicit_total_monthly_350_is_accepted_without_multiplying_area(self):
        space, = crexi._spaces_from_rows([
            "Office A\nUndisclosed\n120 SqFt\nTotal Monthly Rent\n$350"
        ])
        self.assertEqual((space["rate"], space["monthly"]), ("$350/MO", 350))
        self.assertEqual(assess_terms({}, space)["base_monthly"], 350)

    def test_annual_monthly_and_total_units_are_distinct(self):
        for quote, expected in (("$12/SF/YR", 1150), ("$1/SF/MO", 1150),
                                ("$1,150/MO", 1150), ("$13,800/YR", 1150)):
            with self.subTest(quote=quote):
                self.assertEqual(monthly_price(quote, "1,150 SF"), expected)

    def test_missing_or_range_units_are_not_completed_by_guessing(self):
        for quote in ("$350", "$1.15 - $350/SF/MO", "From $350/MO", "$12/SF"):
            with self.subTest(quote=quote):
                self.assertIsNone(monthly_price(quote, "120 SF"))


if __name__ == "__main__":
    unittest.main()
