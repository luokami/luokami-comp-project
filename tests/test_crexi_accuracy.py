import json
import unittest
from unittest.mock import Mock, patch

import tests  # unittest discover -s tests 也先运行隔离初始化
from server.steps import crexi

LISTING_URL = "https://www.crexi.com/lease/properties/42/example"


def space(rate, size=1200):
    return {"rentableSqft": size, "leaseRate": rate}


def item(address, brokers=(), details=()):
    return {"address": [{"fullAddress": address}], "brokers": brokers,
            "leaseDetails": details, "id": "lease-42", "urlSlug": "example"}


class CrexiPriceTests(unittest.TestCase):
    def test_numeric_strings_and_zero_monthly_fall_back_to_explicit_annual(self):
        rows = crexi._item_spaces({"leaseDetails": [
            space({"totalMonthly": 0, "totalAnnual": "$18,000", "perSqftAnnualMin": 99}, "1,200"),
            space({"totalMonthly": "$1,300.25", "totalAnnual": 99999, "perSqftMonthlyMin": 3000}),
        ]})
        self.assertEqual([(r["size"], r["monthly"]) for r in rows],
                         [("1200", 1500), ("1200", 1300.25)])
        self.assertEqual([r["rate"] for r in rows], ["$18,000/YR", "$1,300.25/MO"])

    def test_selected_rate_matches_actual_calculation(self):
        rows = crexi._item_spaces({"leaseDetails": [
            space({"perSqftMonthlyMin": 2, "perSqftAnnualMin": 30}),
            space({"perSqftMonthlyMin": 0, "perSqftAnnualMin": 24}),
            space({"perSqftMonthlyMin": 2950}),
            space({"totalMonthly": "-800", "totalAnnual": "nan", "perSqftAnnualMin": 0}),
        ]})
        self.assertEqual([(r["monthly"], r["rate"]) for r in rows[:2]],
                         [(2400, "$2/SF/MO"), (2400, "$24/SF/YR")])
        self.assertIsNone(rows[2]["monthly"])
        self.assertEqual(rows[2]["suspected_total"], 2950)
        self.assertIsNone(rows[3]["monthly"])
        self.assertIsNone(rows[3]["suspected_total"])

    def test_invalid_size_or_rate_does_not_break_group(self):
        rows = crexi._item_spaces({"leaseDetails": [
            space({"totalMonthly": 1000}, "bad"),
            space({"perSqftMonthlyMin": 1.5}, "1,20"),
            space({"perSqftMonthlyMin": 1.5}, -20),
            space({"totalMonthly": "1,000 - 2,000"}),
            space({"totalMonthly": 1200}),
        ]})
        self.assertEqual([r["monthly"] for r in rows], [None, 1200])

    def test_detail_row_total_first_no_invented_period(self):
        rows = crexi._spaces_from_rows([
            "A\n$2,950/SF/MO\n1,200 SqFt\nTotal Monthly Rent\n$1,400",
            "B\n$45/SF/MO\n1,200 SqFt",
            "C\n$400\n1,200 SqFt",
            "D\nUndisclosed\nRentable SqFt\n1,200\nTotal Monthly Rent: $1,300.50",
            "E\n$24/SF/YR\n1,200 SqFt\nTotal Monthly Rent\n$0",
            "F\n900 SqFt\n$2/SF/MO",
        ])
        self.assertEqual([s["monthly"] for s in rows], [1400, None, None, 1300.5, 2400, 1800])
        self.assertEqual(rows[0]["rate"], "$1,400/MO")
        self.assertEqual(rows[1]["suspected_total"], 45)

    def test_range_total_takes_priority_and_unpaired_unit_is_uncertain(self):
        data = item("10 Main Street, Example, AL")
        data["leaseRateRange"] = {"totalMonthly": 1400, "perSqftAnnual": "22"}
        self.assertEqual(crexi._candidate_from_item(data)["price"], "$1,400/月")
        data["leaseRateRange"]["totalMonthly"] = "$0.00"
        self.assertTrue(crexi._candidate_from_item(data)["price_uncertain"])

    def test_size_range_is_not_a_single_suite(self):
        rate = {"perSqftAnnualMin": 24}
        rows = crexi._item_spaces({"leaseDetails": [
            {"rentableSqftMin": 800, "rentableSqftMax": 1200, "leaseRate": rate},
            {"rentableSqftMin": 1200, "rentableSqftMax": "1,200", "leaseRate": rate},
        ]})
        self.assertEqual([r["monthly"] for r in rows], [2400])
        self.assertEqual(crexi._spaces_from_rows([
            "A\n$24/SF/YR\n800–1,200 SqFt",
            "B\n$24/SF/YR\nRentable SqFt\n800 - 1,200 SF",
            "C\n$24/SF/YR\n-1,200 SF",
        ]), [])

    def test_rate_range_is_not_a_single_quote(self):
        rate = {"perSqftAnnualMin": 12, "perSqftAnnualMax": 24}
        rows = crexi._item_spaces({"leaseDetails": [
            space(rate), space({**rate, "totalMonthly": 1300}),
            space({"perSqftMonthlyMin": 2, "perSqftMonthlyMax": "2.00"}),
        ]})
        self.assertEqual([r["monthly"] for r in rows], [None, 1300, 2400])
        self.assertTrue(rows[0]["price_uncertain"])

    def test_extra_charges_are_not_rent(self):
        rows = crexi._spaces_from_rows([
            "Suite A\nUndisclosed\n500 SqFt\nCAM\n$6/SF/YR",
            "Suite B\n500 SqFt\nParking\n$80/MO",
            "Suite C\n500 SqFt\nLease Rate\n$18/SF/YR\nInsurance\n$60/MO",
            "Suite D\n$12–$24/SF/YR\n500 SqFt",
            "Suite E\n500 SqFt\nTotal Monthly Rent\n$1,000–$1,200",
        ])
        self.assertEqual([r["monthly"] for r in rows], [None, None, 750, None, None])
        self.assertTrue(rows[3]["price_uncertain"])
        self.assertTrue(rows[4]["price_uncertain"])


class CrexiContactTests(unittest.TestCase):
    def test_reject_masked_platform_and_invalid_contacts(self):
        for phone in ["+1 888-273-0423", "0000000000", "999-xxxx", "1234567", "123-456-7890"]:
            self.assertFalse(crexi._is_real_phone(phone), phone)
        for email in ["seller***@example.com", "test@crexi.com", "x@support.crexi.com",
                      "press@crexi.com?subject=hello", "not.valid@host"]:
            self.assertFalse(crexi._is_real_email(email), email)

    def test_one_broker_per_candidate(self):
        brokers = [{"name": "Agent One", "phone": "8882730423", "email": "a***@example.com"},
                   {"name": "Agent Two", "phone": "+1 (205) 555-0123", "email": "two@example.com"},
                   {"name": "Agent Three", "email": "other@example.com"}]
        candidate = crexi._candidate_from_item(item("10 Main St", brokers))
        self.assertEqual((candidate["agent"], candidate["phone"], candidate["email"]),
                         ("Agent Two", "+1 (205) 555-0123", "two@example.com"))

    def test_detail_ignores_unassociated_footer(self):
        page = Mock(url=LISTING_URL)
        page.evaluate.return_value = {
            "brokers": ["Agent One"], "phones": ["205-555-0111"], "emails": ["other@example.com"]}
        result = crexi._detail_candidate(page, LISTING_URL)
        self.assertEqual((result["phone"], result["email"]), ("", ""))

    def test_cross_lookup_needs_same_building_and_returns_api_contact(self):
        target = "10 Main St, Downtown, Birmingham, AL 35203"
        def lookup(entries):
            answer = {"status": 200, "text": json.dumps({"items": entries})}
            with patch.object(crexi, "_api_page"), patch.object(crexi, "_api_fetch", return_value=answer):
                return crexi.lookup_suites_by_address(target)
        invalid = [item(addr, details=[space({"totalMonthly": 700})]) for addr in [
            "10 Side St, Birmingham, AL", "10 Main St, Birmingham, AL 35201",
            "10 Main St, Pelham, AL", "10 Main St, Birmingham, VA"]]
        self.assertEqual(lookup(invalid), {})
        match = item("10 Main Street Suite 12, Birmingham, AL 35203",
                     [{"name": "Agent One", "email": "one@example.com"}])
        self.assertEqual(lookup(invalid + [match])["email"], "one@example.com")

    def test_numbered_streets_and_similar_names_are_distinct(self):
        target = "123 Highway 31, Example, KY"
        self.assertFalse(crexi.same_building(target, "123 Highway 42, Example, KY"))
        self.assertTrue(crexi.same_building(target, "123 Hwy 31 Ste 10, Example, KY"))
        self.assertNotEqual(crexi.store_norm("123 County Road 31"), crexi.store_norm("123 County Road 42"))
        self.assertNotEqual(crexi.store_norm("123 Stevens St"), crexi.store_norm("123 Sterling St"))

    def test_manual_listing_retains_suite(self):
        page = Mock(url=LISTING_URL)
        page.evaluate.return_value = {"h1": "10 Main Street",
                                      "spaces": ["B\n$24/SF/YR\n1,200 SqFt"]}
        with patch.object(crexi.browser, "new_page", return_value=page), \
                patch.object(crexi.browser, "goto_retry"), patch.object(crexi.browser, "shot"), \
                patch.object(crexi.browser, "safe_close"):
            result = crexi.candidates_from_urls([LISTING_URL])
        self.assertEqual(result["candidates"][0]["spaces"][0]["monthly"], 2400)

    def test_slow_detail_reuses_same_page_and_does_not_accept_blank_shell(self):
        page = Mock(url=LISTING_URL)
        page.title.return_value = "Listing"
        page.evaluate.return_value = "Loading"
        ready = crexi.parse_detail_text("10 Main Street For Lease", LISTING_URL)
        blank = crexi.parse_detail_text("", LISTING_URL)
        with patch.object(crexi.browser, "new_page", return_value=page), \
                patch.object(crexi, "open_page", return_value=None) as nav, \
                patch.object(crexi, "_detail_candidate", side_effect=[blank, ready] + [blank]*7), \
                patch.object(crexi.browser, "safe_close"), patch.object(crexi, "_photo_urls", return_value=[]):
            self.assertEqual(crexi.fetch_broker_info(LISTING_URL)["address"], "10 Main Street")
            nav.assert_called_once()
            self.assertTrue(crexi.fetch_broker_info(LISTING_URL)["retryable"])

    def test_detail_redirects_require_same_listing_id_and_site(self):
        page = Mock()
        page.title.return_value = "Listing"
        page.evaluate.return_value = {
            "h1": "10 Main Street", "brokers": [{"name": "Agent One", "phones": ["205-555-0111"]}],
            "spaces": ["B\n$24/SF/YR\n1,200 SqFt"]}
        with patch.object(crexi.browser, "new_page", return_value=page), \
                patch.object(crexi.browser, "goto_retry"), patch.object(crexi.browser, "shot"), \
                patch.object(crexi.browser, "safe_close"):
            for url in (LISTING_URL.replace("/42/", "/421/"), "https://www.crexi.com/search/",
                        LISTING_URL.replace("crexi.com", "other.example.com")):
                page.url = url
                info = crexi.fetch_broker_info(LISTING_URL)
                self.assertTrue(info["gone"])
                self.assertFalse(info["phone"] or info["spaces"] or info["photo_urls"])
                self.assertEqual(crexi.candidates_from_urls([LISTING_URL])["candidates"], [])
            page.url = LISTING_URL.replace("example", "canonical?ref=example")
            info = crexi.fetch_broker_info(LISTING_URL)
            self.assertFalse(info.get("gone"))
            self.assertEqual(info["address"], "10 Main Street")
            self.assertEqual(info["phone"], "205-555-0111")
            self.assertEqual(info["spaces"][0]["monthly"], 2400)
