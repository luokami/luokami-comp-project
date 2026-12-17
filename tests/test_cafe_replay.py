"""Offline CommercialCafe and CommercialSearch detail checks, including snapshot replay."""
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import commercialcafe as cafe, commercialsearch as search
from server.terms_quality import assess_terms


NOTICE = "This site is protected by reCAPTCHA and the Google Privacy Policy and Terms of Service apply."
ADDRESS = "825 Juniper Street Northeast, Atlanta, GA 30308"
URL = "https://www.commercialcafe.com/commercial-property/us/ga/atlanta/825-juniper-st-1/"
UNIT = "#2\nSpace Type\nOffice Condo\nLease Rate\n$84.64/SF/YR\nAdditional Rent\n$6,000/YR\nTotal Space Available\n132 SF"
FORM = "First name\nLast name\nEmail\nPhone number\nMonthly budget\nMessage\nSend Request\n" + NOTICE


def _fetch(body, url=URL, status=200, expanded=None):
    """Mock navigation, page text and the optional local Show All Spaces control."""
    feed = search if "commercialsearch.com/" in url else cafe
    page = Mock(url=url)
    page.title.return_value = "Office for lease"
    current = {"body": body}

    def evaluate(script):
        if script == cafe._DETAIL_JS:
            return dict(current)
        if script == cafe._EXPAND_SPACES_JS:
            if expanded:
                current["body"] = expanded
            return bool(expanded)
        return []

    page.evaluate.side_effect = evaluate
    with patch.object(cafe, "browser") as browser:
        browser.new_page_in.return_value = page
        browser.goto_retry.return_value = Mock(status=status)
        result = feed.fetch_broker_info(url)
        browser.safe_close.assert_called_once_with(page)
        return result


def replay(directory):
    """Replay public text snapshots in memory without storing or requesting any pages."""
    for path in sorted(Path(directory).glob("commercial*_page.json")):
        page = json.loads(path.read_text(encoding="utf-8-sig"))
        yield path.name, _fetch(page["text"], page["url"])


class SharedDetailTests(unittest.TestCase):
    def test_search_rejection_stops_before_parsing(self):
        for feed in (cafe, search):
            with patch.object(feed, "browser") as browser:
                browser.goto_retry.return_value = Mock(status=403)
                result = feed.search_candidates("Atlanta", "GA", 0, 5000)
                self.assertTrue(result["blocked"])
                self.assertFalse(result["candidates"])
                browser.new_page_in.return_value.evaluate.assert_not_called()

    def test_form_notice_does_not_cancel_a_listing_and_challenges_still_block(self):
        body = ADDRESS + "\nSpace Available For Lease 1\n" + UNIT + "\nContacts\nDana Reed\nContact\n" + FORM
        for url in (URL, URL.replace("commercialcafe", "commercialsearch")):
            info = _fetch(body, url)
            self.assertEqual(info["address"], ADDRESS)
            self.assertTrue(info["contact_form"])
            self.assertEqual(info["agent"], "Dana Reed")
            self.assertFalse(info["phone"] or info["email"])
            for message in ("Access Denied", "Complete the reCAPTCHA", "Verify you are human", "CAPTCHA"):
                self.assertTrue(_fetch(message + "\n" + body, url)["blocked"])
            for code in (403, 429):
                self.assertTrue(_fetch(body, url, code)["blocked"])
            self.assertTrue(_fetch(body, url, 404)["gone"])
        self.assertFalse(cafe._detail_fields({"body": ADDRESS + "\n" + NOTICE})["contact_form"])

    def test_additional_rent_and_recurring_fees_belong_to_one_suite(self):
        second = "#8\nSpace Type\nOffice Condo\nLease Rate\n$76.40/SF/YR\nTotal Space Available\n120 SF"
        body = ADDRESS + "\nSpace Available For Lease 2\n" + UNIT + "\nSee More\n" + second
        first, last = _fetch(body)["spaces"]
        self.assertEqual((first["monthly"], last["monthly"]), (931.04, 764))
        self.assertEqual(assess_terms({}, first)["known_monthly"], 1431.04)
        self.assertEqual(assess_terms({}, last)["known_monthly"], 764)
        missing = body.replace("$84.64/SF/YR\n", "")
        unresolved = _fetch(missing)["spaces"][0]
        self.assertIsNone(unresolved["monthly"])
        self.assertEqual(unresolved["size"], "132")

    def test_wrong_or_unpaired_fee_cannot_become_base_rent(self):
        for fee in ("Additional Rent\n$300/MO", "$800/MO\nper desk", "$800/MO\nand up"):
            body = ADDRESS + "\nSpace Available For Lease 1\n" + UNIT.replace("$84.64/SF/YR", fee)
            self.assertIsNone(_fetch(body)["spaces"][0]["monthly"])

    def test_numeric_suite_does_not_take_building_size_or_description_rate(self):
        body = ("3625 Cumberland Blvd SE, Atlanta, GA 30339\nProperty Size\n9,029 SF\n"
                "A 387,300-square-foot office tower. Available at $28.00 per square foot.\n"
                "1 Office Space\n150\nSpace Type\nGeneral Office\nLease Rate\n$26/SF/YR\n"
                "Total Space\n9,029 SF\nAvailable Date\nImmediate\nContacts\nGriff Sims\nContact")
        info = _fetch(body)
        self.assertIsNone(info["building_sf"])
        self.assertEqual(len(info["terms_warnings"]), 2)
        self.assertEqual(info["spaces"][0]["name"], "Suite 150")
        self.assertEqual(info["spaces"][0]["monthly"], 19562.83)
        self.assertEqual(info["available_date"], "Immediate")
        self.assertEqual(info["use_type"], "General Office")

    def test_collapsed_list_is_explicitly_incomplete_until_expanded(self):
        body = ADDRESS + "\nProperty Size\n3,867 SF\n2 Office Spaces\n" + UNIT + "\nShow All Spaces"
        info = _fetch(body)
        self.assertTrue(info["spaces_incomplete"])
        self.assertEqual(info["spaces_total"], 2)
        self.assertEqual(info["building_sf"], 3867)
        self.assertEqual(info["spaces"][0]["building_sf"], 3867)
        full = body.replace("Show All Spaces", "See Details\n" + UNIT.replace("#2", "#8"))
        expanded = _fetch(body, expanded=full)
        self.assertFalse(expanded["spaces_incomplete"])
        self.assertEqual([s["name"] for s in expanded["spaces"]], ["#2", "#8"])

    def test_availability_is_local_to_each_suite(self):
        body = (ADDRESS + "\n2 Office Spaces\n" + UNIT + "\nAvailable Date\n30 Days\nSee Details\n" +
                UNIT.replace("#2", "#8") + "\nAvailable Date\nNow\nContacts\nDana Reed\nContact")
        info = _fetch(body)
        self.assertEqual([s["available_date"] for s in info["spaces"]], ["30 Days", "Now"])
        self.assertFalse(info["available_date"])

    def test_text_contacts_do_not_share_phone_or_email(self):
        body = (ADDRESS + "\nContacts\nDana Reed\nExample Realty\n205-555-0111\nContact Broker\n"
                "Taylor Smith\nExample Realty\ntaylor@example.org\nContact Broker\nProperty Details\n" + FORM)
        info = _fetch(body)
        self.assertEqual(info["broker_names"], ["Dana Reed", "Taylor Smith"])
        self.assertEqual(info["phone"], "205-555-0111")
        self.assertFalse(info["email"])
        self.assertEqual(_fetch(body.replace("205-555-0111", "dana@example.org"))["email"], "dana@example.org")

    def test_missing_card_boundary_cannot_attach_a_neighbors_phone_or_email(self):
        for middle in ("Acre Realty\nSam Greene\nGreen Co", "Sam Greene", "Acre Realty\nGreen Co"):
            body = ADDRESS + "\nContacts\nAvery Reed\n" + middle + "\n205-555-0101\nsam@example.org\nContact Broker"
            with self.subTest(middle=middle):
                info = _fetch(body)
                self.assertEqual(info["agent"].split("（")[0], "Avery Reed")
                self.assertNotIn("Sam Greene", info["agent"])
                self.assertFalse(info["phone"] or info["email"])
                mixed = {"name": "Avery Reed", "text": body.split("Contacts\n")[1],
                         "links": ["tel:205-555-0101", "mailto:sam@example.org"]}
                info = cafe._detail_fields({"body": body, "contacts": [mixed]})
                self.assertFalse(info["phone"] or info["email"])

    def test_name_and_direct_channels_without_company_are_valid(self):
        info = _fetch(ADDRESS + "\nContacts\nAvery Reed\n205-555-0101\navery@example.org\nContact Broker")
        self.assertEqual((info["agent"], info["phone"], info["email"]),
                         ("Avery Reed", "205-555-0101", "avery@example.org"))
