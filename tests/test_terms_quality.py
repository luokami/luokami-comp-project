"""Offline rent evidence, recurring fees and suite isolation."""
import json
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import cbre, cityfeet, commercialcafe, commercialsearch, crexi, loopnet, officespace
from server.terms_quality import assess_terms


class RentEvidenceTests(unittest.TestCase):
    def test_annual_rate_and_separate_explicit_fees(self):
        row, = commercialcafe._spaces_from_body(
            "Suite 401\n1,200 SF\nLease Rate\n$23.50/SF/YR\nCAM\n$3/SF/YR\nInsurance: $45/MO")
        terms = assess_terms({}, row)
        self.assertEqual(terms["base_monthly"], 2350)
        self.assertEqual(terms["known_monthly"], 2695)
        self.assertEqual([fee["kind"] for fee in terms["fees"]], ["CAM", "insurance"])
        self.assertIn("$23.50/SF/YR", terms["raw_price"])
        self.assertEqual(terms["confidence"], "high")

    def test_unconfirmed_costs_do_not_inflate_monthly_subtotal(self):
        terms = assess_terms(dict(price="$1,500/MO", area="800 SF",
                                  raw_price="$1,500/MO\nParking $90/MO\nDeposit $1,200\n"
                                            "CAM $5/SF/YR included\nNNN"))
        self.assertEqual(terms["known_monthly"], 1500)
        self.assertEqual(terms["confidence"], "review")
        self.assertEqual(len(terms["fees"]), 4)
        self.assertTrue(terms["fees"][2]["included"])

    def test_overlapping_or_contradictory_costs(self):
        for raw in ("NNN $6/SF/YR\nCAM $4/SF/YR", "CAM $200/MO\nCAM $300/MO"):
            terms = assess_terms(dict(price="$24/SF/YR", area="1,200", raw_price=raw))
            self.assertEqual(terms["known_monthly"], 2400)
            self.assertEqual(terms["confidence"], "review")

    def test_suite_must_not_inherit_building_values(self):
        card = dict(price="$24/SF/YR", raw_price="$24/SF/YR + CAM $6/SF/YR", area="10000")
        for area in ("", "18 PPL", "500 – 1,500 SF", "1000+ SF", "-18 SF", "1,00 SF"):
            terms = assess_terms(card, dict(rate="$24/SF/YR", size=area))
            self.assertIsNone(terms["area_sf"])
            self.assertIsNone(terms["base_monthly"])
            self.assertFalse(terms["fees"])
        self.assertEqual(assess_terms(card, dict(size="1200", monthly=1300))["base_monthly"], 1300)
        self.assertEqual(assess_terms(card, {})["confidence"], "unknown")

    def test_declared_total_disagrees_with_rate(self):
        terms = assess_terms({}, dict(rate="$24/SF/YR", size="1,000", monthly=2500))
        self.assertIsNone(terms["base_monthly"])
        self.assertIn("不一致", terms["issues"][0])

    def test_ranges_and_qualifiers(self):
        for quote in ("$500/MO + $800/MO", "From $24/SF/YR", "$25–35/SF/YR", "$12/SF", "$500/MO per desk"):
            self.assertIsNone(assess_terms(dict(price=quote, area="900"))["base_monthly"])
        self.assertIsNone(assess_terms(dict(price="$500/MO", area="200", price_uncertain=True))["base_monthly"])


class ParserTests(unittest.TestCase):
    def test_split_and_inline_costs_across_sources(self):
        rate = "$24/SF/YR + CAM $6/SF/YR"
        city, = cityfeet._spaces_from_rows([["101", "800 SF", rate]])
        cafe, = commercialcafe._spaces_from_body("Suite 101\n800 SF\n" + rate)
        crexi_unit, = crexi._spaces_from_rows(["101\n800 SF\n" + rate])
        office, = officespace._table_spaces(["101", "Size", "800 SF", "Price", rate])
        cbre_unit, = cbre._detail_spaces(["Spaces Available", "Suite 101", "800 SF", rate], "")
        search, = commercialsearch._detail_fields({"body": "100 Main St, Boston, MA 02108\n"
            "Space Available For Lease 1\n101\nSpace Type\nOffice\nLease Rate\n" + rate +
            "\nTotal Space Available\n800 SF"})["spaces"]
        for space in (city, cafe, crexi_unit, office, cbre_unit, search):
            with self.subTest(space=space):
                self.assertEqual(space["monthly"], 1600)
                self.assertEqual(assess_terms({}, space)["known_monthly"], 2000)
        self.assertEqual(loopnet._parse_price(rate), "$24/SF/YR")

    def test_fees_or_lower_bounds_cannot_become_base_rent(self):
        for extra in ("NNN: $10/SF/YR", "NNN\n$10/SF/YR", "As low as $250/MO",
                      "From\n$500/MO", "$500/MO\nand up", "$500/MO\n+", "$500/MO\nper seat"):
            row, = commercialcafe._spaces_from_body("Suite 101\n800 SF\n" + extra)
            self.assertIsNone(row["monthly"], extra)
        for label in ("NNN", "Insurance", "Utilities", "Property Tax"):
            self.assertIsNone(loopnet.monthly_price(loopnet._parse_price(label + "\n$6/SF/YR"), "900"))

    def test_crexi_hides_building_area_and_split_qualifiers(self):
        url = "https://www.crexi.com/lease/properties/42/example"
        page = Mock(url=url)
        page.evaluate.return_value = {"building": "34,000 SF", "price": "$1,800/MO"}
        result = crexi._detail_candidate(page, url)
        self.assertEqual(result["area"], "")
        self.assertEqual(result["building_area"], "34000")
        unit, = crexi._spaces_from_rows(["Suite A\n$500/MO\nper desk\n800 SF"])
        self.assertIsNone(unit["monthly"])

    def test_fees_do_not_leak_to_another_suite(self):
        rows = commercialcafe._spaces_from_body(
            "Suite A\n800 SF\n$24/SF/YR\nCAM $6/SF/YR\nSuite B\n800 SF\n$24/SF/YR")
        self.assertEqual([assess_terms({}, row)["known_monthly"] for row in rows], [2000, 1600])

    def test_numeric_room_suffix_is_a_boundary(self):
        rows = officespace._table_spaces("101\nSize\n500 SF\nPrice\n$800/MO\n"
                                         "102B\nSize\n600 SF\nPrice\n$900/MO".splitlines())
        self.assertEqual([row["monthly"] for row in rows], [800, 900])

    def test_loopnet_contacts_are_scoped_and_cleaned(self):
        contact = loopnet._card_contact(dict(agent="Taylor Reed", phone="tel:+12055550101",
                                             email="mailto:taylor@example.org?subject=Unit"))
        self.assertEqual(contact["phone"], "+12055550101")
        self.assertEqual(contact["email"], "taylor@example.org")
        unknown = loopnet._card_contact({"text": "Contact Broker\n205-555-0101"})
        self.assertFalse(unknown["phone"] or unknown["agent"])
        mixed = loopnet._card_contact({"text": "Listed by Taylor Reed\nBroker: Dana Reed\n205-555-0101"})
        self.assertFalse(mixed["phone"] or mixed["agent"])


class ListingIsolationTests(unittest.TestCase):
    url = "https://www.cityfeet.com/cont/listing/example/"
    address = "100 Main St, Birmingham, AL 35203"

    def detail(self, data, url=None):
        page = Mock(url=url or self.url)
        page.title.return_value = "Listings"
        page.evaluate.return_value = data
        with patch.object(cityfeet, "browser") as browser:
            browser.new_listing_page.return_value = page
            browser.stop_requested.return_value = False
            browser.goto_retry.return_value = Mock(status=200)
            return cityfeet.fetch_broker_info(self.url)

    def test_only_one_named_card_can_supply_contacts(self):
        data = {"body": self.address + "\n$1,500/MO\nOther Name\n205-555-0100",
                "mail": "unrelated@example.org", "tel": "205-555-0101"}
        result = self.detail(data)
        self.assertEqual(result["address"], self.address)
        self.assertFalse(result["agent"] or result["phone"] or result["email"])
        data["contacts"] = [{"name": "Taylor Reed", "links": ["tel:205-555-0102"]},
                            {"name": "Dana Reed", "links": ["mailto:dana@example.org"]}]
        scoped = self.detail(data)
        self.assertEqual((scoped["agent"], scoped["phone"], scoped["email"]),
                         ("Taylor Reed", "205-555-0102", ""))

    def test_unknown_and_redirected_addresses_not_used(self):
        self.assertTrue(self.detail({"body": "$1,500/MO\nNearby Listings\n" + self.address})["unverified_address"])
        self.assertTrue(self.detail({"body": self.address}, self.url.replace("example", "other"))["unverified_address"])
        with patch.object(cityfeet, "fetch_broker_info", side_effect=[
                {"price": "$1,000/MO"}, {"address": self.address, "price": "$1,200/MO"}]):
            result = cityfeet.candidates_from_urls([self.url + "2", self.url])
        self.assertEqual([c["address"] for c in result["candidates"]], [self.address])

    def test_cityfeet_filters_same_city_wrong_state_and_neighboring_city(self):
        cards = [dict(text="100 Main St\n" + location, url=self.url)
                 for location in ("Birmingham, MI 48009", "Homewood, AL 35209", "Birmingham, AL 35203")]
        with patch.object(cityfeet, "browser"), patch.object(
                cityfeet.listing_access, "search_page", return_value=(cards, {})):
            result = cityfeet.search_candidates("Birmingham", "AL", 0, 5000)
        self.assertEqual([c["address"] for c in result["candidates"]], [self.address])

    def test_candidates_keep_distinct_suites_and_collapse_exact_duplicates(self):
        addresses = [self.address.replace("St,", f"St Suite {n},") for n in (101, 102, 101)]
        cards = [dict(text=addr, url=f"https://www.loopnet.com/Listing/{i}/") for i, addr in enumerate(addresses)]
        with patch.object(loopnet, "browser") as browser, patch.object(loopnet, "_throttle"), patch.object(
                loopnet.listing_access, "search_page", return_value=(cards, {})), patch.object(
                loopnet, "_parse_total_pages", return_value=1), patch.object(loopnet.paginate, "check"):
            browser.new_listing_page.return_value.url = loopnet._search_url("Birmingham", "AL", 0, 5000, 1)
            result = loopnet.search_candidates("Birmingham", "AL", 0, 5000)
        self.assertEqual([c["address"] for c in result["candidates"]], addresses[:2])
        items = [dict(address=[dict(fullAddress=addr)]) for addr in addresses]
        with patch.object(crexi, "_api_page"), patch.object(crexi, "_api_search", return_value={
                "status": 200, "text": json.dumps({"items": items})}):
            result = crexi.search_candidates("Birmingham", "AL", 0, 5000)
        self.assertEqual([c["address"] for c in result["candidates"]], addresses[:2])
