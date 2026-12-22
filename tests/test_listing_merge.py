"""Pure merge and price checks. All listings and contacts are fictional."""
import unittest
from unittest.mock import patch

import tests  # Also initialize offline config under unittest discover -s tests.
from server import pipeline
from server.steps import crexi, cross_lookup


class PriceTests(unittest.TestCase):
    def test_explicit_quote_units(self):
        for text, expected in (
            ("$12/SF/YR", 1200), ("$1.25/SF/MO", 1500),
            ("$12,000/year", 1000), ("$1,000.50/月", 1000.50),
            ("$1.50 / Sq. Ft. / Month", 1800),
        ):
            with self.subTest(text=text):
                self.assertEqual(pipeline._main_listing_price({"price": text, "area": "1,200 SF"}), expected)

    def test_unsafe_card_quotes_rejected(self):
        for text in ("$0/MO", "$2,950/SF/MO", "$12–$24/SF/YR", "$1,500",
                     "$2 950/MO", "$1.00/hour", "$12/SF", "$9,00/MO", "From $200/MO"):
            with self.subTest(text=text):
                self.assertIsNone(pipeline._main_listing_price({"price": text, "area": "500"}))
        for size in ("", "25 PPL", "500–2500 SF", "0"):
            self.assertIsNone(pipeline._main_listing_price({"price": "$12/SF/YR", "area": size}))
        for value in (0, -1, None, "100", True, float("inf"), float("nan")):
            self.assertFalse(pipeline._valid_monthly(value))

    def test_detail_quote_does_not_borrow_card_area(self):
        card = {"price": "$14/SF/YR", "area": "50000", "price_uncertain": True}
        pipeline._merge_listing_terms(card, {"price": "$24/SF/YR"})
        self.assertIsNone(pipeline._main_listing_price(card))
        pipeline._merge_listing_terms(card, {"price": "$24/SF/YR", "area": "500", "price_uncertain": False})
        self.assertEqual(pipeline._main_listing_price(card), 1000)
        pipeline._merge_listing_terms(card, {"agent": "Alex Reed"})
        self.assertEqual(pipeline._main_listing_price(card), 1000)

    def test_crexi_uncertain_detail_cannot_replace_api_total(self):
        card = {"source": "crexi", "price": "$1,300/月", "area": ""}
        pipeline._merge_listing_terms(card, {"price": "$24/SF/YR", "area": "50000", "price_uncertain": True})
        self.assertEqual(pipeline._main_listing_price(card), 1300)
        self.assertEqual(card["area"], "")

    def test_api_prices_survive_empty_detail_and_missing_quotes_are_filled_by_suite(self):
        a = {"name": "Suite 100", "monthly": 1300, "size": "900"}
        b = {"name": "Ste. 101", "monthly": None, "size": ""}
        self.assertEqual(pipeline._merge_crexi_spaces([a, b], []), [a, b])
        detail = [{"name": "100", "monthly": 900, "size": "600"},
                  {"name": "101", "monthly": 1600, "size": "1000"},
                  {"name": "102", "monthly": 1750, "size": "1100"}]
        self.assertEqual(pipeline._merge_crexi_spaces([a, b], detail), [a, *detail[1:]])

    def test_detail_must_not_replace_another_building(self):
        address = "123 Main St, Birmingham, AL"
        self.assertFalse(pipeline._different_building(address, "123 Main Street, Birmingham, AL 35203"))
        self.assertTrue(pipeline._different_building(address, "123 Other St, Birmingham, AL 35203"))
        self.assertTrue(pipeline._different_building(address, "123 Main St, Denver, CO"))
        self.assertTrue(pipeline._different_building("123 Main St", "123 Other St, Birmingham, AL 35203"))


class ContactTests(unittest.TestCase):
    def test_no_mixing_of_brokers(self):
        target = {"agent": "Avery Reed（Example Realty）", "phone": "205-555-0101"}
        for name in ("", "Other Person", "Avery Reed (Other Company)"):
            self.assertFalse(cross_lookup.merge_contact(
                target, {"agent": name, "email": "other@example.org"}, cross_source=True))
        self.assertNotIn("email", target)
        self.assertTrue(cross_lookup.merge_contact(
            target, {"agent": "AVERY REED (Example Realty)", "phone": "205-555-0102",
                     "email": "avery@example.org"}, cross_source=True))
        self.assertEqual(target["phone"], "205-555-0101")
        self.assertEqual(target["email"], "avery@example.org")
        self.assertFalse(cross_lookup.merge_contact({"phone": "205-555-0103"}, target))

    def test_contact_only_lookup_survives_detail_failure_and_skips_self(self):
        hit = {"listing_url": "https://example.org/test", "agent": "Avery Reed",
               "email": "avery@example.org"}
        with patch.object(crexi, "lookup_suites_by_address", return_value=hit) as lookup, \
                patch.object(crexi, "fetch_broker_info", side_effect=TimeoutError):
            self.assertEqual(cross_lookup.lookup_contact("123 Main St", "crexi"), {})
            lookup.assert_not_called()
            actual = cross_lookup.lookup_contact("123 Main St", "commercialcafe")
            self.assertEqual(actual["email"], hit["email"])

    def test_wrong_building_cannot_supply_a_contact(self):
        address = "123 Main St, Birmingham, AL 35203"
        hit = {"listing_url": "https://example.org/test", "address": address, "agent": "Avery Reed"}
        wrong = {"address": "123 Other St, Birmingham, AL 35203",
                 "agent": "Avery Reed", "email": "other@example.org"}
        with patch.object(crexi, "lookup_suites_by_address", return_value=hit), \
                patch.object(crexi, "fetch_broker_info", return_value=wrong):
            self.assertEqual(cross_lookup.lookup_contact(address, "commercialcafe"), {})
