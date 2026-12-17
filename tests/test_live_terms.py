"""Regression checks based on public listing formats, with no live requests."""
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import officespace, cbre, commercialsearch


class OfficeTableTests(unittest.TestCase):
    def spaces(self, text):
        return officespace._detail_fields({"text": "2 Spaces Available\n" + text})["spaces"]

    def test_number_only_and_final_unit_keep_own_terms(self):
        rows = self.spaces("""Sort by:
Name
Price
Size
Workspace
110
Size
1,372 SF
Can fit*
10 PPL
Price
$1,715 /MO
Show more
Suite 203
Size
1,552 SF
Can fit*
1 - 12 PPL
Price
$2,199 /MO
Show more
*OfficeSpace.com is suggesting 1 person = 125 SF.
Property Details
Property Size
50,000 SF""")
        self.assertEqual([(s["name"], s["size"], s["monthly"]) for s in rows],
                         [("Suite 110", "1372", 1715), ("Suite 203", "1552", 2199)])

    def test_summary_and_description_are_not_part_of_price(self):
        data = officespace._detail_fields({"text": """40,000 SF of shops
1 Space Available
Private Office
Suite N
Size
2,250 SF
Can fit*
1 - 18 PPL
Price
$3,375 /MO
Description
2,250 SF Suite
40,000 SF of shops
CAM $3.50/sf included."""})
        self.assertEqual(data["spaces"][0]["monthly"], 3375)
        self.assertEqual(data["spaces"][0]["size"], "2250")

    def test_uncertain_terms_do_not_yield_a_monthly_rent(self):
        for value in ("$1,517 - $7,000 /MO", "$125/MO\nper desk", "from $199/MO", "$125/MO\nLeased",
                      "$125/MO\nShow more\nLeased"):
            with self.subTest(value=value):
                rows = self.spaces("Suite 103\nSize\n6,000 SF\nPrice\n" + value)
                self.assertIsNone(rows[0]["monthly"])
        self.assertEqual(self.spaces("Virtual Office\nCan fit*\n1 PPL\nPrice\n$105 /MO\n"
                                     "*OfficeSpace.com 1 person = 125 SF."), [])

    def test_incomplete_unit_cannot_borrow_price(self):
        rows = self.spaces("Suite A\nSize\n1,000 SF\nSuite B\nSize\n500 SF\nPrice\n$18/SF/YR")
        self.assertEqual([(r["name"], r["monthly"]) for r in rows], [("Suite B", 750)])

    def test_single_unnamed_space_and_unpriced_area(self):
        text = "1 Space Available\nSize\n2,250 SF\nPrice\n$1200/MO"
        self.assertEqual(officespace._detail_fields({"text": text})["spaces"][0]["monthly"], 1200)
        info = officespace._detail_fields({"text": text.replace("$1200/MO", "Contact for pricing")})
        self.assertEqual(info["area"], "2250")
        self.assertIsNone(info["spaces"][0]["monthly"])

    def test_capacity_cannot_swallow_next_unit(self):
        self.assertEqual(self.spaces("Suite 1\nSize\n600 SF\nCan fit*\nSuite 2\nPrice\n$300/MO"), [])

    def test_description_and_zero_spaces_do_not_introduce_extra_units(self):
        body = "1 Space Available\nSuite 101\nSize\n500 SF\nPrice\n$1200/MO\nDescription\nSuite 2\nSize\n800 SF\nPrice\n$300/MO"
        self.assertEqual(len(officespace._detail_fields({"text": body})["spaces"]), 1)
        self.assertEqual(officespace._detail_fields({"text": body.replace("1 Space", "0 Spaces")})["spaces"], [])

    def test_freeform_rooms_without_field_labels_still_work(self):
        rows = self.spaces("Suite 101\n500 SF\n$24/SF/YR\nSuite 102\n600 SF\n$20/SF/YR")
        self.assertEqual([r["monthly"] for r in rows], [1000, 1000])


class CbreLiveTests(unittest.TestCase):
    header = "People & Offices\nCareers\nAbout Us\nSearch Results\n2400 Acton Road\nBirmingham, AL 35243\n"

    def parse(self, text):
        lines = cbre._detail_lines(self.header + text)
        return cbre._detail_spaces(lines, cbre._detail_rate(lines))

    def test_navigation_does_not_end_lease_section(self):
        rows = self.parse("Lease Price\n$18.50/sqft/yr\nLocation Description\nDowntown\nSpaces Available\n"
                          "Building 100, Suite 100\n6,288 sqft\nBuilding 100, Suite 105\n7,672 sqft\n"
                          "Pricing Information\nLease Rate\n$18.50/sqft/yr\nLease Rate Type\nModified Gross")
        self.assertEqual([r["name"] for r in rows], ["Building 100, Suite 100", "Building 100, Suite 105"])
        self.assertEqual([r["monthly"] for r in rows], [9694, 11827.67])

    def test_only_identical_explicit_summary_rate_supplies_period(self):
        unit = "Spaces Available\nFirst Floor Suite\n3,920 sqft\nOffice\n$23/sqft\nStatus\nAvailable"
        for rate, expected in (("$23/sqft/yr", 7513.33), ("$24/sqft/yr", None),
                               ("$23/sqft", None), ("$23", None)):
            self.assertEqual(self.parse("Lease Price\n" + rate + "\n" + unit)[0]["monthly"], expected)
        self.assertIsNone(self.parse("Lease Price\n$23/sqft/yr\n" + unit +
                                     "\nPricing Information\nLease Rate\n$28/sqft/yr")[0]["monthly"])

    def test_wait_for_delayed_table(self):
        url = "https://www.cbre.com/properties/details/US-SMPL-12345/2400-acton-road"
        pg = Mock(url=url)
        partial = self.header + "Lease Price\n$23/sqft/yr"
        final = partial + "\nSpaces Available\nFirst Floor Suite\n3,920 sqft\nStatus\nAvailable"
        reads = iter([partial, partial, final, final])
        pg.evaluate.side_effect = lambda script: {"text": final} if script == cbre._DETAIL_JS else next(reads)
        with patch.object(cbre.browser, "new_page_in", return_value=pg), patch.object(cbre, "_open"), \
                patch.object(cbre.browser, "safe_close"), patch.object(cbre, "_reveal_contacts", return_value=[]):
            self.assertEqual(cbre.fetch_broker_info(url)["spaces"][0]["monthly"], 7513.33)
            self.assertGreaterEqual(pg.wait_for_timeout.call_count, 3)

    def test_period_and_lower_bound_qualifiers(self):
        for suffix in ("and up", "+", "/mo"):
            text = f"Lease Price\n$23/sqft/yr\nSpaces Available\nFirst Floor Suite\n3,920 sqft\n$23/sqft\n{suffix}"
            self.assertIsNone(self.parse(text)[0]["monthly"])
        self.assertFalse(cbre._detail_rate(["Lease Price", "$23/sqft/yr", "and up"]))


class CommercialSearchLiveTests(unittest.TestCase):
    address = "200 Cahaba Park Circle, Birmingham, AL 35242"
    body = (address + "\nSpace Available For Lease 2\n2121\nSpace Type\nOffice Building\n"
            "Lease Rate\n$15/SF/YR\nTotal Space Available\n2,014 SF\nAttachments\nPhotos\n"
            "Floor\n1\nSee More\n301 Beacon\nSpace Type\nOffice\nLease Rate\n$16/SF/YR\n"
            "Total Space Available\n15,000 SF\nDivisible Space\n5,000 - 15,000 SF\n"
            "Contacts\nAvery Reed\nProperty Details\nProperty Size\n32,000 SF")

    def parse(self, body):
        return commercialsearch._detail_fields({"body": body})

    def test_parse_custom_and_numeric_names(self):
        result = self.parse(self.body)
        self.assertEqual(result["address"], self.address)
        self.assertEqual([(s["name"], s["size"], s["monthly"]) for s in result["spaces"]],
                         [("Suite 2121", "2014", 2517.50), ("301 Beacon", "15000", 20000)])
        self.assertTrue(result["price_uncertain"])
        self.assertEqual(result["price"], "")

    def test_missing_fields_do_not_cross_boundaries(self):
        for bad in ("Contact for pricing", "$13 - $17/SF/YR", "$15/SF/YR\nper desk",
                    "Additional Rent\n$15/SF/YR", "$15/SF/YR+", "$15/SF/YR\nand up"):
            with self.subTest(bad=bad):
                rows = self.parse(self.body.replace("$15/SF/YR", bad))["spaces"]
                self.assertIsNone(rows[0]["monthly"])
                self.assertEqual(rows[1]["monthly"], 20000)
        self.assertFalse(self.parse(self.body.replace("301 Beacon\nSpace Type", "301 Beacon"))["spaces"])
        self.assertEqual(len(self.parse(self.body.replace("Attachments", "Status\nLeased"))["spaces"]), 1)

    def test_related_and_missing_address_do_not_supply_terms(self):
        self.assertFalse(self.parse(self.address + "\nNearby Listings\n" + self.body)["spaces"])
        self.assertFalse(self.parse(self.body.replace(self.address, ""))["spaces"])

    def test_placeholder_and_floor_are_not_room_names(self):
        for missing in ("See More", "Floor\n1"):
            rows = self.parse(self.body.replace("See More\n301 Beacon", missing))["spaces"]
            self.assertEqual([r["name"] for r in rows], ["Suite 2121"])

    def test_manual_and_automatic_links_use_same_parser(self):
        url = "https://www.commercialsearch.com/commercial-property/us/al/birmingham/example/"
        cafe = commercialsearch._cc
        page = Mock(url=url)
        page.evaluate.side_effect = lambda js: {"body": self.body} if js == cafe._DETAIL_JS else []
        with patch.object(cafe.browser, "new_page_in", return_value=page), patch.object(cafe.browser, "goto_retry"), \
                patch.object(cafe.browser, "safe_close"), patch.object(cafe, "_wait_challenge"):
            manual, = commercialsearch.candidates_from_urls([url])["candidates"]
            auto = commercialsearch.fetch_broker_info(url)
            self.assertEqual(manual["spaces"], auto["spaces"])
            self.assertEqual(manual["spaces"][0]["monthly"], 2517.50)
