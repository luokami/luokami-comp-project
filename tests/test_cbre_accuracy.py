"""Offline CBRE cards, lease terms and broker isolation."""
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import cbre


def parse_spaces(text):
    lines = cbre._detail_lines(text)
    return cbre._detail_spaces(lines, cbre._detail_rate(lines))


class CBRELocationTests(unittest.TestCase):
    def test_exact_city_state_zip_and_single_line(self):
        for address in ("123 Main St\nBirmingham, AL 35203", "123 Main St, Birmingham, AL 35203-1234",
                        "123 Main St\nBIRMINGHAM, al", "123 Main St, Birmingham, AL 35203, USA"):
            with self.subTest(address=address):
                row = cbre._parse_card("Office For Lease\n" + address + "\n800 sqft", "Birmingham", "AL")
                self.assertIn("123 Main St", row["address"])
        for address in ("123 Main St\nNorth Birmingham, AL 35203", "123 Main St\nHoover, AL",
                        "123 Main St\nBirmingham, MI 48009", "123 Main St", "Birmingham, AL 35203"):
            with self.subTest(address=address):
                self.assertFalse(cbre._parse_card("Office For Lease\n" + address, "Birmingham", "AL"))
        self.assertTrue(cbre.matches_location("123 Main St, St. Louis, MO 63101", "St Louis", "mo"))
        self.assertFalse(cbre.matches_location("123 Main St, East St. Louis, MO", "St Louis", "MO"))

    def test_no_zip_in_detail_still_identifies_wrong_city(self):
        lines = cbre._detail_lines("123 Main St\nHoover, AL\nFor Lease\nSpaces Available\nSuite 101")
        _, addr = cbre._detail_address(lines)
        self.assertEqual(addr, "123 Main St, Hoover, AL")
        self.assertFalse(cbre.matches_location(addr, "Birmingham", "AL"))

    def test_card_broker_and_sale_only(self):
        text = "Medical For Lease\nTower Plaza\n123 Main St\nBirmingham, AL 35203\n800 sqft\nRate Negotiable\nTim Example"
        self.assertEqual(cbre._parse_card(text, "Birmingham", "AL")["agent"], "Tim Example")
        self.assertFalse(cbre._parse_card(text.replace("For Lease", "For Sale"), "Birmingham", "AL"))
        self.assertTrue(cbre._parse_card(text.replace("For Lease", "For Sale/Lease"), "Birmingham", "AL"))

    def test_empty_page_markers_and_still_loading(self):
        for txt in ("No matching results", "No Results", "0 Results", "There are no results which match your criteria."):
            self.assertRegex(txt, cbre._EMPTY)
        for txt in ("10 Results", "No results yet, loading", "Loading..."):
            self.assertNotRegex(txt, cbre._EMPTY)


class CBREQuoteTests(unittest.TestCase):
    def test_grouped_area_across_card_overview_suite_and_building(self):
        header = "Office For Lease\n123 Example St\nBirmingham, AL 35203\n"
        for raw in ("12232", "12,232", "12，232", "12 232", "12\u00a0232", "12\u202f232",
                    "12\u2009232", "12, 232", "12 ， 232", "12,\n232", "12，\n232"):
            with self.subTest(raw=raw):
                value = raw + " sqft"
                card = cbre._parse_card(header + value, "Birmingham", "AL")
                self.assertEqual(card["area"], "12232")
                body = header + f"Building Size: {value}\nTotal Space Available\n{value}"
                info = cbre._detail_fields({"text": body})
                self.assertEqual((info["area"], info["building_sf"]), ("12232", 12232))
                unit, = parse_spaces(f"Spaces Available\nSuite 101 {value}\n$1.15/sqft/mo")
                self.assertEqual((unit["name"], unit["size"], unit["monthly"]),
                                 ("Suite 101", "12232", 14066.8))
                self.assertFalse(unit["price_uncertain"])

    def test_grouping_never_uses_suffix_or_converts_ranges(self):
        for raw in ("12，23", "1,23,456", "12 23 232", "12, 23", "12.232", "12，\n23",
                    "12，232 - 15，500", "12 232 to 15 500", "0"):
            with self.subTest(raw=raw):
                unit, = parse_spaces(f"Spaces Available\nSuite 101\n{raw} SF\n$1.15/SF/MO")
                self.assertTrue(unit["price_uncertain"])
                self.assertIsNone(unit["monthly"])
                self.assertFalse(unit["size"])
                self.assertFalse(cbre._detail_area([f"Total Space Available: {raw} SF"], []))

    def test_multiple_groups_and_separate_suites(self):
        units = parse_spaces("Spaces Available\nSuite 101\n1，234，567 SF\n$1,500/MO\n"
                             "Suite 202\n1 200 SF\n$24/SF/YR")
        self.assertEqual([(u["name"], u["size"], u["monthly"]) for u in units],
                         [("Suite 101", "1234567", 1500), ("Suite 202", "1200", 2400)])

    def test_grouped_area_boundaries(self):
        header = "Office For Lease\n123 Example St\nBirmingham, AL 35203\n"
        card = cbre._parse_card(header + "Suite 101 800 SF", "Birmingham", "AL")
        self.assertEqual(card["area"], "800")
        for raw, expected in (("1,\n234,\n567", "1234567"), ("12，\n\n800", "12800"),
                              ("12\n800", ""), ("2\t800", ""), ("Floor: 2 800", ""),
                              ("12，\u200b800", ""), ("12．800", ""), ("12'800", "")):
            with self.subTest(raw=raw):
                unit, = parse_spaces(f"Spaces Available\nSuite 101\n{raw} SF\n$1.15/SF/MO")
                self.assertEqual(unit["size"], expected)
                self.assertEqual(unit["price_uncertain"], not expected)
                if not expected:
                    self.assertIsNone(unit["monthly"])

    def test_qualified_amount_only(self):
        for raw, expected in (("$24.50", ""), ("$24.50/sqft", ""), ("$24 - $30/SF/YR", ""),
                              ("$1,200/MO+", ""), ("$500/MO per desk", ""), ("$1,500/MO", "$1,500/MO"),
                              ("$24.50 / sqft / yr", "$24.50/SF/YR"), ("$2/sq ft/mo", "$2/SF/MO"),
                              ("$24.50\nper square foot per year", "$24.50/SF/YR")):
            with self.subTest(value=raw):
                self.assertEqual(cbre._detail_rate(cbre._detail_lines("Lease Price\n" + raw)), expected)

    def test_suite_boundaries_and_range_protection(self):
        for next_name in ("Suite#202", "Suite202", "Ste. 202", "Unit 202", "2nd Floor", "#202"):
            with self.subTest(next_name=next_name):
                suites = parse_spaces(f"Spaces Available\nSuite 101\n500 SF\n{next_name}\n$24/SF/YR")
                self.assertEqual(len(suites), 2)
                self.assertFalse(any(s["monthly"] for s in suites))
        suites = parse_spaces("Spaces Available\nSuite 1\n100-500 SF\nLease Rate\n$20/SF/YR")
        self.assertIsNone(suites[0]["monthly"])

    def test_closed_and_unpriced_suites(self):
        for status in ("Status: Leased", "Status\nNot Available", "Occupied", "Withdrawn"):
            self.assertEqual(parse_spaces("Spaces Available\nSuite 1\n500 SF\n$24/SF/YR\n" + status), [])
        for extra in ("Electricity", "CAM", "Additional Rent", "Parking", "Insurance"):
            with self.subTest(extra=extra):
                suite, = parse_spaces("Spaces Available\nSuite 1\n500 SF\n" + extra + "\n$24/SF/YR")
                self.assertIsNone(suite["monthly"])

    def test_building_total_is_not_each_suites_rent(self):
        text = "Spaces Available\nSuite A\n600 SF\nSuite B\n900 SF\nPricing Information\nLease Price\n"
        self.assertEqual([s["monthly"] for s in parse_spaces(text + "$1,200/MO")], [None, None])
        self.assertEqual([s["monthly"] for s in parse_spaces(text + "$24/SF/YR")], [1200, 1800])
        for fields in ("Minimum Space Available\n1,200 SF", "Total Space Available\n2,25 SF",
                       "Total Space Available\n0 SF",
                       "Minimum Space Available\n500 SF\nTotal Space Available\n2,000 SF"):
            self.assertFalse(cbre._detail_area(fields.splitlines(), []))
        self.assertEqual(cbre._detail_area(["Total Space Available", "2,250 SF"], []), "2250")

    def test_broker_only_reads_own_contact_links(self):
        pg, person = Mock(), Mock()
        pg.query_selector_all.return_value = [person]
        person.get_attribute.return_value = "brokerCard__broker"
        person.inner_text.return_value = "Avery Reed\nPhone\nEmail"
        person.evaluate.return_value = ["tel:2055550101", "mailto:avery@example.org?subject=test"]
        pg.evaluate.return_value = {"tel": ["tel:2055550199"]}
        self.assertEqual(cbre._reveal_contacts(pg), [
            {"name": "Avery Reed", "phone": "2055550101", "email": "avery@example.org"}])
        pg.evaluate.assert_not_called()

    def test_redirect_to_other_listing_is_ignored(self):
        url = "https://www.cbre.com/properties/details/US-SMPL-12345/123-main"
        page = Mock(url=url.replace("12345", "123456"))
        page.evaluate.return_value = "123 Main St\nBirmingham, AL\nLease Rate\n$1,400/MO"
        with patch.object(cbre.browser, "new_page_in", return_value=page), \
                patch.object(cbre.browser, "safe_close"), patch.object(cbre, "_open"):
            self.assertTrue(cbre.fetch_broker_info(url)["gone"])
