"""Crexi public page replay. Fixtures use compact, anonymized excerpts of observed layouts."""
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import crexi


URL = "https://www.crexi.com/lease/properties/42/offline"


def listing(name, area, rate, *, building=10000, use="Office", extra="", description="", agent=""):
    return (
        f"123 Example St, Atlanta, GA 30315 For Lease\nView phone number\n{rate}\nRequest Info\n"
        f"Building Details\nProperty Type\n{use}\nTotal Building SqFt\n{building:,}\n"
        f"Available on\n**********\nSpaces\n{name}\n{rate}\n{area:,} SqFt\n"
        f"Space / Unit\n{name}\nRate (Per SqFt/{rate[-2:]})\n{rate}\nRentable SqFt\n{area:,}\n"
        f"{extra}\nRequest Floorplan\nRequest Tour\nBuilding description\n{description}\n"
        f"Listing Contacts\n{agent}\nSimilar Properties\nSuite 999\n$999/MO\nAvailable now\n"
        "Listing Contacts\nOther Person\n(404) 555-0199\nother@example.com"
    )


class CrexiReplay(unittest.TestCase):
    def fetch(self, status=200, title="For Lease", text=""):
        page = Mock(url=URL)
        page.title.return_value = title

        def evaluate(script, *args):
            if script == crexi._DETAIL_JS:
                return {"text": text, "h1": "123 Main St", "spaces": ["Suite 12\n$24/SF/YR\n900 SF"]}
            if "document.body" in script:
                return text
            return 1

        page.evaluate.side_effect = evaluate
        with patch.object(crexi.browser, "new_page", return_value=page), \
                patch.object(crexi.browser, "goto_retry", return_value=Mock(status=status)) as goto, \
                patch.object(crexi.browser, "safe_close") as close, \
                patch.object(crexi, "_photo_urls", return_value=["photo"]) as photos:
            result = crexi.fetch_broker_info(URL)
            self.assertTrue(goto.call_args.kwargs["return_response"])
            close.assert_called_once_with(page)
            if result.get("gone") or result.get("blocked") or result.get("status") == "fail":
                photos.assert_not_called()
                self.assertFalse(result["spaces"] or result["address"])
            return result

    def test_http_errors_prevent_detail_or_photo_extraction(self):
        for code in (403, 429):
            self.assertTrue(self.fetch(status=code)["blocked"])
        for code in (404, 410):
            self.assertTrue(self.fetch(status=code)["gone"])
        self.assertEqual(self.fetch(status=503)["status"], "fail")

    def test_same_url_error_text_is_not_a_listing(self):
        self.assertTrue(self.fetch(title="Access Denied")["blocked"])
        self.assertTrue(self.fetch(text="Access Denied\nReference #123")["blocked"])
        self.assertTrue(self.fetch(text="This listing is no longer available.")["gone"])
        self.assertTrue(self.fetch(title="Property not found")["gone"])

    def test_recaptcha_notice_alone_is_not_a_challenge(self):
        result = self.fetch(text="123 Main St\nThis site is protected by reCAPTCHA.")
        self.assertEqual(result["spaces"][0]["monthly"], 1800)
        self.assertEqual(result["photo_urls"], ["photo"])

    def test_oversized_suite_and_total_conflicts(self):
        page = listing("Suite 1", 28300, "$70/SF/MO", building=7170, extra="Total Monthly Rent\n$800")
        d = crexi.parse_detail_text(page, URL)
        self.assertEqual(d["building_sf"], 7170)
        self.assertEqual(d["area"], "")
        self.assertEqual(len(d["term_conflicts"]), 2)
        self.assertTrue(d["spaces"][0]["price_uncertain"])
        self.assertFalse(d["available_date"])
        self.assertFalse(d["agent"])

    def test_per_sf_as_total_is_not_validated_by_matching_digits(self):
        page = listing("G5", 400, "$1,450/SF/MO", building=150000,
                       extra="Total Monthly Rent\n$1,450\nTotal Rate (Per SqFt/MO)\n$1,450/SF/MO",
                       agent="Example Broker\n•••-•••-1234\n••••@••••••.com")
        d = crexi.parse_detail_text(page, URL)
        self.assertTrue(d["term_conflicts"])
        self.assertEqual(d["agent"], "Example Broker")
        self.assertTrue(d["contact_hidden"])
        self.assertFalse(d["contact_form"])
        self.assertFalse(d["phone"] or d["email"])

    def test_distinct_base_and_total_rate(self):
        page = listing("Space 1", 1437, "$47/SF/YR", use="Retail",
                       extra="Total Monthly Rent\n$6,371\nTotal Rate (Per SqFt/YR)\n$53.20/SF/YR\n"
                       "Suite G: ±1,437 SF. Available January 1, 2027. Can be combined with Suite H.",
                       description="Asking $47.00/SF/yr NNN; CAM, taxes and insurance estimated at $6.20/SF/yr.")
        d = crexi.parse_detail_text(page, URL)
        space, = d["spaces"]
        self.assertFalse(d["term_conflicts"])
        self.assertEqual((space["name"], space["monthly"], space["quoted_total_monthly"]),
                         ("Suite G", 5628.25, 6371))
        self.assertEqual(space["available_date"], "January 1, 2027")
        self.assertIn("$6.20/SF/yr", space["raw_price"])
        self.assertEqual(space["use_type"], "Retail")
        self.assertNotIn("$999", space["raw_price"])

    def test_rate_inside_expanded_space_and_visible_contact(self):
        text = listing("Suite F", 1930, "$23/SF/YR", use="Retail",
                       extra="4. Lease terms: $23.00/SF/yr NNN, 5-year term.",
                       agent="Alex Example\nPRO\nLIC:\nGA 123456\n(404) 555-0123\nalex@example.org")
        page = Mock(url=URL)
        page.evaluate.return_value = {"text": text, "contact_form": True,
                                      "spaces": ["Space / Unit\nSuite F\nRentable SqFt\n1,930"]}
        d = crexi._detail_candidate(page, URL)
        space, = d["spaces"]
        self.assertEqual((space["name"], space["monthly"]), ("Suite F", 3699.17))
        self.assertIn("NNN", space["raw_price"])
        self.assertTrue(d["contact_form"])
        self.assertEqual((d["phone"], d["email"]), ("(404) 555-0123", "alex@example.org"))

    def test_conflicts_and_evidence_from_api(self):
        d = crexi._candidate_from_item({
            "propertyTypes": ["Office", "Retail"], "totalBuildingSqft": 900,
            "leaseDetails": [{"spaceName": "Suite 2", "rentableSqft": 1000, "availableOn": "2027-04-01",
                              "leaseRate": {"perSqftAnnual": 24, "totalMonthly": 1100}}]})
        space, = d["spaces"]
        self.assertEqual(len(d["term_conflicts"]), 2)
        self.assertEqual(space["available_date"], "2027-04-01")
        self.assertEqual(space["building_sf"], 900)
        self.assertIn("$24/SF/YR", space["raw_price"])
        self.assertIn("$1,100/MO", space["raw_price"])

    def test_matching_visible_text_supplements_dom_contact_only_for_same_agent(self):
        page = listing("G5", 400, "$24/SF/YR", agent="Alex Example\n(404) 555-0123\nalex@example.org")
        info = crexi.parse_detail_text(page, URL, dom={"brokers": [{"name": "Alex Example"}]})
        self.assertEqual(info["email"], "alex@example.org")
        info = crexi.parse_detail_text(page, URL, dom={"brokers": [{"name": "Other Broker"}]})
        self.assertFalse(info["phone"] or info["email"])

    def test_rate_with_inconsistent_label_is_not_accepted(self):
        page = listing("G5", 400, "$24/SF/YR").replace("Rate (Per SqFt/YR)", "Rate (Per SqFt/MO)")
        self.assertTrue(crexi.parse_detail_text(page, URL)["term_conflicts"])

    def test_rounded_rate_does_not_conflict_with_monthly_total(self):
        d = crexi.parse_detail_text(listing("#1", 6800, "$10.59/SF/YR",
                                           extra="Total Monthly Rent\n$6,000"), URL)
        self.assertFalse(d["term_conflicts"])
        self.assertEqual(d["spaces"][0]["monthly"], 6000)
