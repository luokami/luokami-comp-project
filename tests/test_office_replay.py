"""Offline checks for CBRE and OfficeSpace. Replay saved pages with
python -B -m tests.test_office_replay PATH_TO_LIVE1217
"""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import tests
from server.steps import cbre, officespace


def parse_cbre(text):
    lines = cbre._detail_lines(text)
    spaces = cbre._detail_spaces(lines, cbre._detail_rate(lines))
    return {**cbre._detail_metadata(lines, spaces), "spaces": spaces,
            "address": cbre._detail_address(lines)[1], "agent": cbre._detail_agents(lines, 1),
            "contact_form": cbre._has_contact_form("\n".join(lines))}


class OfficeReplay(unittest.TestCase):
    def test_cbre_spec_and_partial_floor_do_not_merge_with_previous_suite(self):
        info = parse_cbre("""Office For Lease
3445 Peachtree, a 286,997 square foot building, located in Buckhead.
Total Space Available
365,804 sqft
Spaces Available
Suite 220
2,792 sqft
Office
$38/sqft
Status
Available
Spec Suite 300
22,819 sqft
Office
$38/sqft
Spec Suite
Partial 8th Floor
24,053 sqft
Office
$42/sqft
Get in touch
Other properties in this area
Building Size: 15,000 SF""")
        self.assertEqual(info["building_sf"], 286997)
        self.assertEqual([(s["name"], s["size"]) for s in info["spaces"]],
                         [("Suite 220", "2792"), ("Spec Suite 300", "22819"), ("Partial 8th Floor", "24053")])
        for s in info["spaces"]:
            self.assertEqual((s["use_type"], s["available_date"], s["building_sf"]), ("Office", "", 286997))
            self.assertIsNone(s["monthly"])  # No billing period on these rates.

    def test_cbre_mixed_uses_and_dates_are_local_to_each_unit(self):
        info = parse_cbre("Office / Retail For Lease\nBuilding Size\n10,000 SF\nSpaces Available\n"
                          "Suite 101\n500 SF\nSpace Use\nRetail\nAvailable Date: Feb 1, 2032\n"
                          "Suite 102\n650 SF\nOffice\nAvailable Now\nSuite 103\n800 SF\nStatus\nAvailable")
        self.assertEqual((info["use_type"], info["available_date"]), ("Office / Retail", ""))
        self.assertEqual([(s["use_type"], s["available_date"]) for s in info["spaces"]],
                         [("Retail", "Feb 1, 2032"), ("Office", "Now"), ("Office / Retail", "")])

    def test_cbre_contact_buttons_never_submit_forms_or_combine_brokers(self):
        pg, card, form, phone, mail = (Mock() for _ in range(5))
        pg.query_selector_all.return_value = [card]
        card.get_attribute.return_value = "brokerCard__broker"
        card.inner_text.return_value = "Avery Reed\nPhone\nEmail"
        card.query_selector_all.return_value = [form, phone, mail]
        form.evaluate.return_value = False
        phone.evaluate.return_value = mail.evaluate.return_value = True
        card.evaluate.side_effect = [[], ["tel:2055550101"], ["mailto:avery@example.org?subject=leasing"]]
        self.assertEqual(cbre._reveal_contacts(pg), [
            {"name": "Avery Reed", "phone": "2055550101", "email": "avery@example.org"}])
        form.dispatch_event.assert_not_called()
        card.inner_text.return_value = "Avery Reed\nSam Green\nPhone"
        self.assertEqual(cbre._reveal_contacts(pg), [])
        self.assertEqual(card.evaluate.call_count, 3)

    def test_negotiable_cbre_listing_still_reads_public_broker_card(self):
        url = "https://www.cbre.com/properties/details/US-SMPL-12345/123-main"
        pg = Mock(url=url)
        body = ("123 Main St\nBirmingham, AL 35203\nOffice For Lease\nContact Broker For Pricing\n"
                "Get in touch\nAvery Reed\nPhone\nEmail")
        pg.evaluate.side_effect = lambda js: {"text": body} if js == cbre._DETAIL_JS else body
        with patch.object(cbre.browser, "new_page_in", return_value=pg), patch.object(cbre, "_open"), \
                patch.object(cbre, "extract_profile_url"), patch.object(cbre.browser, "safe_close"), \
                patch.object(cbre, "_reveal_contacts", return_value=[
                    {"name": "Avery Reed", "phone": "2055550101", "email": ""}]):
            info = cbre.fetch_broker_info(url)
        self.assertEqual((info["agent"], info["phone"], info["price"]), ("Avery Reed", "2055550101", ""))
        self.assertFalse(info["contact_form"])

    def test_officespace_inquiry_cannot_become_contact_or_area(self):
        for use in ("Virtual Office\nVirtual Office", "Dedicated Desk - Coworking\nCoworking Spaces"):
            text = ("Lucid Private Offices\nChoose coworking or a private office.\n1 Space Available\n"
                    + use + "\nCan fit*\n1 PPL\nPrice per Person\nInquire for pricing\n"
                    "*OfficeSpace.com is suggesting 1 person = 125 SF.\nContact an expert\n"
                    "Avery Reed\nExample Realty\nYour name\nCompany\nPhone\n+1\nEmail\nSubmit Inquiry\n"
                    "Nearby Listings\nOffice\nAvailable Now\nBuilding Size: 5,000 SF")
            info = officespace._detail_fields({"text": text})
            self.assertIn(use.splitlines()[0], info["use_type"])
            self.assertNotIn("Private", info["use_type"])
            self.assertTrue(info["contact_form"])
            self.assertEqual((info["price"], info["phone"], info["email"], info["available_date"]), ("", "", "", ""))
            self.assertIsNone(info["building_sf"])
            self.assertEqual(info["spaces"], [])

    def test_officespace_mixed_table_keeps_building_and_unit_fields_apart(self):
        info = officespace._detail_fields({"text": """2 Spaces Available
Private Office
Suite A
Size
750 SF
Price
$1,200 /MO
Date Available
Now
Suite B
Retail
Size
800 SF
Price
$1,900 /MO
Available From: 2030-02-01
Property Details
Property Size
48,000 SF"""})
        self.assertEqual((info["use_type"], info["available_date"]), ("Private Office / Retail", ""))
        self.assertEqual([(s["use_type"], s["available_date"], s["monthly"], s["building_sf"])
                          for s in info["spaces"]], [("Private Office", "Now", 1200, 48000),
                                                   ("Retail", "2030-02-01", 1900, 48000)])

    def test_form_labels_and_prefilled_fields_are_not_a_broker(self):
        fields = "Your Name\nJamie Reed\nPhone\n2055550101\nEmail\njamie@example.org\nSubmit Inquiry"
        info = officespace._detail_fields({"text": "Contact an expert\n" + fields,
                                          "contacts": [{"name": "Jamie Reed", "links": ["tel:2055550101"]}]})
        self.assertEqual((info["agent"], info["phone"], info["email"]), ("", "", ""))
        self.assertTrue(info["contact_form"])
        self.assertEqual(cbre._detail_agents(["Get in touch", *fields.splitlines()]), "")

    def test_officespace_freeform_uses_and_visible_card(self):
        info = officespace._detail_fields({
            "text": ("Suite A\nPrivate Office\n750 SF\n$1200/MO\nAvailable Now\n"
                     "Suite B\nWarehouse\n800 SF\n$1900/MO\nContact an expert\nAvery Reed\nExample Realty"),
            "contacts": [{"name": "Avery Reed", "text": "Phone: 205-555-0101\nEmail: avery@example.org"}]})
        self.assertEqual((info["phone"], info["email"]), ("205-555-0101", "avery@example.org"))
        self.assertEqual([(s["use_type"], s["available_date"]) for s in info["spaces"]],
                         [("Private Office", "Now"), ("Warehouse", "")])


if __name__ == "__main__":
    if len(sys.argv) == 1:
        unittest.main()
    for source in ("cbre", "officespace"):
        files = sorted(Path(sys.argv[1]).glob(source + "_*_page.json"))
        if not files:
            raise SystemExit(f"No {source} pages in {sys.argv[1]}")
        for page in files:
            text = json.loads(page.read_text(encoding="utf-8-sig"))["text"]
            info = parse_cbre(text) if source == "cbre" else officespace._detail_fields({"text": text})
            units = info.pop("spaces")
            print(page.name, info, "units", len(units), "with size", sum(bool(s["size"]) for s in units),
                  "with monthly rent", sum(bool(s["monthly"]) for s in units))
