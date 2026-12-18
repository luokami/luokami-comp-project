"""Offline samples for the two feeds sharing the CommercialCafe parser."""
import unittest
from unittest.mock import Mock, patch

import tests  # noqa: F401  Isolate the database even under unittest discover -s tests.
from server.steps import commercialcafe as cafe, commercialsearch


ADDRESS = "101 Bullitt Lane, Oxmoor, Louisville, KY 40222"
URL = "https://www.commercialcafe.com/commercial-property/us/ky/louisville/test/"


class CafePricing(unittest.TestCase):
    def test_adjacent_suites_cannot_share_a_rate_or_area(self):
        body = (
            "Suite A\nSpace Type\nOffice\nLease Rate\nContact for pricing\nTotal Space\n500 SF\n"
            "Suite B\nLease Rate\n$24/SF/YR\nTotal Space\n2,000 SF\n"
            "Unit 3\nLease Rate\n$1.50/SF/MO\n"
            "Ste. 4\nTotal Space\n1,250 SF\nLease Rate\n$1,800 / MO\n"
            "Nearby Listings\nSuite X\n$2,999/MO\n200 SF"
        )
        result = cafe._detail_fields({"body": body})
        self.assertEqual([(s["name"], s["size"], s["monthly"]) for s in result["spaces"]],
                         [("Suite A", "500", None), ("Suite B", "2000", 4000),
                          ("Unit 3", "", None), ("Ste. 4", "1250", 1800)])
        self.assertTrue(result["price_uncertain"])

    def test_units_and_thousands(self):
        for display, expected in [("$24 / SF / YR", 2400), ("$1.5/sq ft/mo", 1800),
                                  ("$36,000 / year", 3000), ("$2,600/month", 2600)]:
            with self.subTest(display=display):
                space, = cafe._spaces_from_body(f"Suite 3\nLease Rate\n{display}\nTotal Space\n1,200 SF")
                self.assertEqual(space["monthly"], expected)
                self.assertEqual(space["size"], "1200")

    def test_ranges_and_zero_are_not_a_single_offer(self):
        for text in ("$24 - $36/SF/YR\n1,200 SF", "$24/SF/YR\n1,200 – 5,000 SF",
                     "From $3,000/MO\n800 SF", "$0/MO\n800 SF", "$24/SF\n800 SF",
                     "$2950/SF/MO\n500 SF", "$25/SF/YR\n$26/SF/YR\n700 SF",
                     "$29/SF/YR\n500 SF\n800 SF", "$25 - $40/SF/YR\n100 - 900 SF"):
            with self.subTest(text=text):
                space, = cafe._spaces_from_body(f"Suite 2\n{text}")
                self.assertIsNone(space["monthly"])
                self.assertTrue(space["price_uncertain"])
                self.assertTrue(cafe._parse_card(ADDRESS + "\n" + text)["price_uncertain"])

    def test_property_size_does_not_substitute_for_rentable_size(self):
        body = ADDRESS + "\nFor Lease\n$15.25/SF/YR\nProperty Size\n80,000 SF"
        result = cafe._detail_fields({"body": body})
        self.assertEqual(result["address"], ADDRESS)
        self.assertFalse(result["spaces"])
        self.assertFalse(result["area"])
        self.assertTrue(result["price_uncertain"])
        self.assertTrue(cafe._parse_card(body)["price_uncertain"])

    def test_per_seat_and_negative_values_are_not_whole_suite_rent(self):
        for price, size in [("$800/MO per person", "1000 SF"), ("$800/MO per desk", "1000 SF"),
                            ("$800/MO per seat", "1000 SF"), ("$800/MO per workstation", "1000 SF"),
                            ("$800/MO\nper person", "1000 SF"), ("$800/MO/desk", "1000 SF"),
                            ("-$800/MO", "1000 SF"), ("− $800/MO", "1000 SF"),
                            ("$20/SF/YR", "-1000 SF"), ("$800/MO", "−1,000 SF")]:
            with self.subTest(price=price, size=size):
                body = f"Lease Rate\n{price}\nTotal Space\n{size}"
                space, = cafe._spaces_from_body("Suite A\n" + body)
                self.assertIsNone(space["monthly"])
                self.assertTrue(space["price_uncertain"])
                self.assertTrue(cafe._parse_card(ADDRESS + "\n" + body)["price_uncertain"])
                self.assertFalse(cafe._detail_fields({"body": body})["spaces"])
                if size.startswith(("-", "−")):
                    self.assertFalse(space["size"])
                if price.startswith(("-", "−")):
                    self.assertFalse(space["rate"])

    def test_non_rent_charges_never_supply_the_lease_rate(self):
        for fee in ("CAM\n$6/SF/YR", "Parking Fee | $90/MO", "$60/MO parking",
                    "Common Area Maintenance\n$8/SF/YR", "Operating Expenses\n$10/SF/YR"):
            with self.subTest(fee=fee):
                unknown = "Suite A\n500 SF\nLease Rate\nContact for pricing\n" + fee
                space, = cafe._spaces_from_body(unknown)
                self.assertEqual((space["rate"], space["monthly"]), ("", None))
                known = unknown.replace("Contact for pricing", "$24/SF/YR")
                self.assertEqual(cafe._spaces_from_body(known)[0]["monthly"], 1000)

    def test_single_summary_and_card(self):
        text = ADDRESS + "\nFor Lease | $25/SF/YR\nAvailable Space\n1,200 SF"
        parsed = cafe._parse_card(text)
        self.assertEqual((parsed["price"], parsed["area"]), ("$25/SF/YR", "1200"))
        self.assertFalse(parsed["price_uncertain"])
        self.assertTrue(cafe._parse_card(text + "\n3 spaces available")["price_uncertain"])
        self.assertEqual(cafe._detail_fields({"body": text})["spaces"][0]["monthly"], 2500)


class CafeContacts(unittest.TestCase):
    def test_same_broker_only(self):
        data = {"body": ADDRESS + "\nContact Listing Broker\nJane Example\nExample Realty",
                "contacts": [{"name": "Other Agent", "links": ["tel:2055550101"]},
                             {"name": "Jane Example", "links": ["tel:+1-205-555-0102",
                                                                "mailto:jane%40example.org?subject=Listing"]}]}
        result = cafe._detail_fields(data)
        self.assertEqual(result["agent"], "Jane Example（Example Realty）")
        self.assertEqual(result["phone"], "+1-205-555-0102")
        self.assertEqual(result["email"], "jane@example.org")

    def test_ignore_masks_support_and_other_contacts(self):
        fields = cafe._broker_fields("Contacts\nJane Example\nExample Realty", [
            {"name": "Someone Else", "links": ["tel:2055550101"]},
            {"name": "Jane Example", "links": ["tel:205***0100", "mailto:j***@example.org",
                                                "mailto:agent@commercialcafe.com", "mailto:support@example.org"]},
        ])
        self.assertEqual((fields["phone"], fields["email"]), ("", ""))
        self.assertEqual(cafe._agent_from_body("Contacts\nLocation\nPOI\nNearby Listings"), "")

    def test_recommendations_and_neighboring_agent_names_are_not_contact_fields(self):
        cards = [{"name": "Jane Example", "links": ["tel:2055550102"]},
                 {"name": "Other Broker", "links": ["mailto:other@example.org"]}]
        fields = cafe._broker_fields("Contacts\nJane Example\nOther Broker", cards)
        self.assertEqual((fields["agent"], fields["email"]), ("Jane Example", ""))
        fields = cafe._detail_fields({"body": ADDRESS + "\nSimilar Listings\nContacts\nJane Example",
                                      "contacts": cards})
        self.assertEqual((fields["agent"], fields["phone"], fields["email"]), ("", "", ""))

    def test_detail_and_manual_url_preserve_contact_and_skip_missing_address(self):
        page = Mock(url=URL)
        data = {"body": ADDRESS + "\nFor Lease\n$20/SF/YR\nProperty Size\n40,000 SF",
                "contacts": [{"name": "Jane Example", "links": ["tel:2055550102", "mailto:j@example.org"]}]}
        page.evaluate.side_effect = [data, []]
        with patch.object(cafe.browser, "new_page_in", return_value=page), \
                patch.object(cafe.browser, "goto_retry"), patch.object(cafe.browser, "safe_close"):
            candidate, = cafe.candidates_from_urls([URL])["candidates"]
        self.assertEqual(candidate["address"], ADDRESS)
        self.assertEqual(candidate["agent"], "Jane Example")
        self.assertEqual(candidate["phone"], "2055550102")
        self.assertEqual(candidate["email"], "j@example.org")
        self.assertTrue(candidate["price_uncertain"])
        with patch.object(cafe, "fetch_broker_info", return_value={"agent": "Jane", "price": "$1,000/MO"}):
            self.assertEqual(cafe.candidates_from_urls([URL])["candidates"], [])

    def test_shared_card_parser_keeps_source_and_uses_checked_pagination(self):
        page = Mock(url="https://www.commercialsearch.com/office/us/ky/louisville/")
        cards = [{"text": ADDRESS + "\nFor Lease $25/SF/YR\n3 spaces available / 450 - 775 SF",
                  "url": URL.replace("commercialcafe.com", "commercialsearch.com")}]
        page.evaluate.side_effect = [
            cards, cards, "", {"current": 1},
        ]
        with patch.object(cafe.browser, "new_page_in", return_value=page), \
                patch.object(cafe.browser, "goto_retry"), patch.object(cafe.browser, "safe_close"), \
                patch.object(cafe.browser, "shot", return_value="") as screenshot:
            result = commercialsearch.search_candidates("Louisville", "KY", 0, 3000)
        self.assertTrue(commercialsearch.SEQUENTIAL_PAGES)
        self.assertEqual(result["candidates"][0]["source"], "commercialsearch")
        self.assertTrue(result["candidates"][0]["price_uncertain"])
        screenshot.assert_called_once_with(page, "search_commercialsearch", pending_fonts=True)
