"""Offline CBRE regressions. Replay the Phoenix snapshots via
python -B -m tests.test_cbre_direct PATH_TO_RETEST1217
"""
import csv
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import tests
from server.steps import cbre


URL = "https://www.cbre.com/properties/details/US-SMPL-12345/phoenix"
HEADER = "10201 S 51st St\nPhoenix, AZ 85044\nFor Lease\nOffice For Lease - Available Immediately\n"
FORM = "\nName*\nEmail*\nRole\nCompany\nTelephone*\nMessage\nSend"
BROKER = "Associated Contacts\nAvery Reed\n602 555 0101\navery@example.org\nAR"


class CbreDirect(unittest.TestCase):
    def test_named_card_and_inquiry_form_can_coexist(self):
        body = HEADER + BROKER + FORM + "\nGet in touch\nJamie Green\nPhone\nEmail"
        info = cbre._detail_fields({"text": body})
        self.assertTrue(info["contact_verified_card"])
        self.assertTrue(info["contact_form"])
        self.assertEqual((info["agent"], info["phone"], info["email"]),
                         ("Avery Reed", "602 555 0101", "avery@example.org"))
        self.assertEqual(info["contacts"], [
            {"name": "Avery Reed", "phone": "602 555 0101", "email": "avery@example.org"}])

    def test_multiple_cards_never_share_direct_fields(self):
        info = cbre._detail_fields({"text": HEADER + "Associated Contacts\nJamie Green\n602-555-0102\n"
                                    "JG\nDaniel West\ndaniel@example.org\nDW\n" + BROKER + FORM})
        self.assertEqual([(c["name"], c["phone"], c["email"]) for c in info["contacts"]],
                         [("Jamie Green", "602-555-0102", ""), ("Daniel West", "", "daniel@example.org"),
                          ("Avery Reed", "602 555 0101", "avery@example.org")])
        self.assertEqual(info["agent"], "Avery Reed")
        split = cbre._contact_fields([], [
            {"name": "Avery Reed", "phone": "602 555 0101", "email": ""},
            {"name": "Avery Reed", "phone": "", "email": "other@example.org"}])
        self.assertEqual((split["phone"], split["email"]), ("602 555 0101", ""))

    def test_missing_masked_or_form_only_values_are_not_verified(self):
        for body in ("Associated Contacts\nAvery Reed\n602-***-0101\nmasked@example.org",
                     "Associated Contacts\nAvery Reed" + FORM + "\nUser Input\n6025550102\nclient@example.org",
                     "Associated Contacts\nCustomer Support\n6025550102\nsupport@example.org",
                     "Get in touch\nAvery Reed\nPhone\nEmail\nOther properties in this area\n" + BROKER):
            with self.subTest(body=body):
                info = cbre._detail_fields({"text": HEADER + body})
                self.assertFalse(info["contact_verified_card"])
                self.assertEqual((info["contacts"], info["phone"], info["email"]), ([], "", ""))

    def test_final_body_after_button_overrides_unrelated_broker_name(self):
        before = HEADER + "Contact Broker For Pricing\nGet in touch\nJamie Green\nPhone\nEmail"
        page = Mock(url=URL)
        state = {"body": before, "delayed": False}

        def read(js):
            if js == cbre._DETAIL_JS:
                return {"text": before}
            if state["delayed"]:
                state["delayed"] = False
                return before
            return state["body"]

        page.evaluate.side_effect = read

        def reveal(_):
            state["body"] = HEADER + BROKER + FORM
            state["delayed"] = True
            return []

        with patch.object(cbre.browser, "new_page_in", return_value=page), patch.object(cbre, "_open"), \
                patch.object(cbre.browser, "safe_close"), patch.object(cbre, "extract_profile_url"), \
                patch.object(cbre, "_reveal_contacts", side_effect=reveal):
            info = cbre.fetch_broker_info(URL)
            self.assertEqual((info["agent"], info["phone"]), ("Avery Reed", "602 555 0101"))
            self.assertTrue(info["contact_verified_card"])
            self.assertTrue(info["contact_form"])
            state["body"] = before

            def redirect(pg):
                pg.url = URL.replace("12345", "12346")
                return reveal(pg)

            with patch.object(cbre, "_reveal_contacts", side_effect=redirect):
                result = cbre.fetch_broker_info(URL)
                self.assertTrue(result["gone"])
                self.assertFalse(result["contact_verified_card"])

    def test_each_transient_panel_uses_its_own_name(self):
        pg, card, btn = Mock(), Mock(), Mock()
        pg.query_selector_all.return_value = [card]
        card.get_attribute.return_value = "brokerCard__broker"
        card.inner_text.return_value = "Jamie Green\nPhone\nEmail"
        card.query_selector_all.return_value = [btn, btn]
        btn.evaluate.return_value = True
        card.evaluate.return_value = []
        pg.evaluate.side_effect = [HEADER + BROKER + FORM,
                                   HEADER + "Associated Contacts\nJamie Green\n602-555-0102\nJG" + FORM]
        intro, last = cbre._reveal_contacts(pg)
        self.assertEqual((intro["name"], intro["phone"]), ("Avery Reed", "602 555 0101"))
        self.assertEqual((last["name"], last["phone"], last["email"]), ("Jamie Green", "602-555-0102", ""))

    def test_descriptive_contiguous_line_is_not_another_unit(self):
        body = (HEADER + "Lease Price\n$20.25/sqft/yr\nSpaces Available\n"
                "Suite B110\n2,186 sqft\n$20.25/sqft\nStatus\nAvailable\nLease Type\nDirect\n"
                "Suite B110 is contiguous with Suite B115, creating a combined area of approximately ±4,840 RSF.\n"
                "Suite A220\n1,166 sqft\n$20.50/sqft\nSuite B165\n2,829 sqft\n$20.25/sqft/yr\n"
                "Suite A120\n2,292 sqft\n$20.25/sqft/yr")
        units = cbre._detail_fields({"text": body})["spaces"]
        self.assertEqual([(s["name"], s["size"], s["monthly"]) for s in units],
                         [("Suite B110", "2186", None), ("Suite A220", "1166", None),
                          ("Suite B165", "2829", 4773.94), ("Suite A120", "2292", 3867.75)])
        self.assertTrue(all(s["use_type"] == "Office" and s["available_date"] == "Immediately" for s in units))
        info = cbre._detail_fields({"text": HEADER.replace("Office For Lease - Available Immediately",
                                                            "Industrial For Sale/Lease - Available December 2026")})
        self.assertEqual((info["use_type"], info["available_date"]), ("Industrial", "December 2026"))

    def test_query_denial_stops_refresh_but_ignores_unrelated_resources(self):
        query = {}
        response = Mock(status=429, url="https://www.cbre.com/fonts/font.woff",
                        headers={"Retry-After": "80"})
        cbre._observe_query(response, query)
        self.assertEqual(query, {})
        response.url = "https://www.cbre.com/listings-api/propertylistings/query?x=1"
        cbre._observe_query(response, query)
        page = Mock()
        with self.assertRaises(cbre._PageError):
            cbre._open(page, URL, "ready", query=query)
        self.assertEqual(query["error"]["retry_after"], "80")
        page.reload.assert_not_called()
        page.goto.assert_not_called()

    def test_list_skeleton_waits_for_stable_local_cards(self):
        page = Mock()
        card = {"text": "Office For Lease\n10201 S 51st St\nPhoenix, AZ 85044", "url": URL}
        pages = iter([[], [], [{"url": URL, "text": ""}], [], [], [], [], [], [card], [card], [card]])
        page.evaluate.side_effect = lambda js: next(pages) if js == cbre._CARDS_JS else "0 Results"
        with patch.object(cbre.browser, "new_page_in", return_value=page), patch.object(cbre, "_open"), \
                patch.object(cbre, "_apply_office_filter"), \
                patch.object(cbre.browser, "safe_close"), patch.object(cbre.browser, "shot", return_value=""):
            result = cbre.search_candidates("Phoenix", "AZ", 0, 5000)
        self.assertEqual(result["status"], "pass")
        self.assertEqual([r["listing_url"] for r in result["candidates"]], [URL])
        self.assertGreaterEqual(page.wait_for_timeout.call_count, 9)


def replay(directory):
    with (directory / "CBRE原页补核.csv").open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    if len(rows) != 4:
        raise ValueError("Expected four Phoenix snapshot references")
    for row in rows:
        path = directory / row["快照文件"]
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        info = cbre._detail_fields(data)
        expected = (row["地址"], row["用途"], row["原页具名联系人"], row["公开电话"], row["公开邮箱"])
        actual = tuple(info[k] for k in ("address", "use_type", "agent", "phone", "email"))
        if actual != expected or not info["contact_verified_card"]:
            raise AssertionError(f"{path.name} does not match the reference card")
        print(path.name, "matched", info["use_type"], "units", len(info["spaces"]),
              "monthly", sum(bool(s["monthly"]) for s in info["spaces"]))


if __name__ == "__main__":
    if len(sys.argv) == 1:
        unittest.main()
    replay(Path(sys.argv[1]))
