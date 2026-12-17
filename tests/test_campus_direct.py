"""园区多门牌与套间原文回放，联系人为虚构示例。"""
import unittest
from unittest.mock import patch

import tests
from server.steps import cityfeet, loopnet


MAIN = "2025 N 3rd St, Phoenix, AZ 85004"
LOOP_ROW = ("Space\tSpace Use\tSize\tRental Rate\tTerm\tBuild-Out\tAvailability\t\n"
            "Details\n3rd Floor, Ste {}\tOffice\t{} SF\t{} /SF/YR\tNegotiable\tFull Build-Out\tNow\tDetails\n")
CITY_HEADER = ("2025 N 3rd St\nPhoenix, AZ 85004  Encanto\nProperty Details\n"
               "Name\tSpace Use\tSize\tRent\tDetails\n")
CITY_ROW = ("3rd Floor Ste {}\tOffice\t{} SF\t{} USD/SF/YR\t\n\n{}\n\n"
            "Date available: Now\nLease term: Negotiable\nService type: Full Service Gross\n"
            "Built out as: Standard Office\nSpace Type: Relet\n")


class CampusReplay(unittest.TestCase):
    def test_loopnet_keeps_both_buildings_without_reusing_primary_zip(self):
        text = (MAIN + "\n2 Spaces Available\nThe Brookstone | 2025 N 3rd St\n" +
                LOOP_ROW.format("B156", "856", "$25.75") + "The Brookstone | 340 E Palm Ln - Brookstone\n" +
                LOOP_ROW.format("A350", "1,000", "$25.75"))
        result = loopnet.parse_detail_text(text)
        self.assertTrue(result["is_campus"])
        self.assertEqual(result["campus_addresses"], [MAIN, "340 E Palm Ln, Phoenix, AZ"])
        self.assertEqual(len(result["spaces"]), 1)
        self.assertEqual(result["spaces"][0]["building_address"], MAIN)
        other = result["campus_spaces"][1]
        self.assertEqual(other["building_address"], "340 E Palm Ln, Phoenix, AZ")
        self.assertFalse(other["building_unverified"])
        self.assertEqual((other["build_out"], other["lease_term"]), ("Full Build-Out", "Negotiable"))

    def test_explicit_other_zip_does_not_disappear(self):
        other = "340 E Palm Ln, Phoenix, AZ 85006"
        info = loopnet.parse_detail_text(MAIN + "\n1 Space Available\nCenter | " + other + "\n" +
                                         LOOP_ROW.format("A300", "2,799", "$19.00"))
        self.assertEqual(info["campus_spaces"][0]["building_address"], other)
        self.assertFalse(info["spaces"])

    def test_identical_street_different_building_labels_are_ambiguous(self):
        text = MAIN + "\n2 Spaces Available\n"
        for building in ("A", "B"):
            text += f"Center | 2025 N 3rd St - Building {building}\n" + LOOP_ROW.format("101", "200", "$16")
        info = loopnet.parse_detail_text(text)
        self.assertTrue(info["is_campus"])
        self.assertEqual(len(info["campus_spaces"]), 2)
        self.assertTrue(all(row["building_unverified"] for row in info["campus_spaces"]))

    def test_campus_description_cannot_assign_address_by_suite_prefix(self):
        info = cityfeet.parse_detail_text(
            CITY_HEADER + CITY_ROW.format("A300", "2,799", "$19.00", "$19.00/SF YEAR ONE RATE!!!!") +
            CITY_ROW.format("A350", "1,000", "$25.75", "Year 1 special of $19/SF! No construction.") +
            "Description\nThe Brookstone at 340 E Palm Lane and 2025 N 3rd Street.")
        self.assertEqual(info["campus_addresses"], [MAIN, "340 E Palm Lane, Phoenix, AZ"])
        a, b = info["spaces"]
        self.assertTrue(a["building_unverified"] and b["building_unverified"])
        self.assertFalse(a["building_address"] or b["building_address"])
        self.assertEqual(a["description"], "$19.00/SF YEAR ONE RATE!!!!")
        self.assertEqual(b["description"], "Year 1 special of $19/SF! No construction.")
        self.assertEqual(b["service_type"], "Full Service Gross")
        self.assertEqual(b["rate"], "$25.75 USD/SF/YR")

    def test_only_row_scoped_address_can_confirm_a_campus_unit(self):
        info = cityfeet.parse_detail_text(
            CITY_HEADER + CITY_ROW.format("101", "200", "$16", "Building address: 340 E Palm Ln") +
            CITY_ROW.format("102", "200", "$16", "Garden suite") + "Description\nA three-building office campus.")
        direct, unresolved = info["spaces"]
        self.assertEqual(direct["building_address"], "340 E Palm Ln, Phoenix, AZ")
        self.assertTrue(unresolved["building_unverified"])

    def test_multi_building_without_explicit_street_and_explicit_label_on_loopnet(self):
        info = cityfeet.parse_detail_text(CITY_HEADER + CITY_ROW.format("318", "2,907", "$54", "Private balcony") +
                                          "Description\nA three-building, Class A property.")
        self.assertTrue(info["spaces"][0]["building_unverified"])
        page = loopnet.parse_detail_text("2398 E Camelback Rd, Phoenix, AZ 85016\n1 Space Available\n"
                                         "Biltmore Center | 2390 E camelback Rd - Biltmore Center I\n" +
                                         LOOP_ROW.format("318", "2,907", "$54"))
        self.assertEqual(page["campus_spaces"][0]["building_address"], "2390 E camelback Rd, Phoenix, AZ")

    def test_conflicting_rent_and_construction_remain_scoped(self):
        info = cityfeet.parse_detail_text(
            CITY_HEADER + CITY_ROW.format("1010A", "200", "$16.00", "Shared office for only $595.00 per month!!") +
            CITY_ROW.format("1910", "1,886", "$19.95", "Currently under construction. Only $3,135 per month.") +
            "Description\nBuilding security is provided 24/7 building wide. Payroll $7,777/month.")
        cheap, construction = info["spaces"]
        self.assertAlmostEqual(cheap["monthly"], 16 * 200 / 12)
        self.assertIn("$595.00", cheap["description"])
        self.assertNotIn("construction", cheap["description"])
        self.assertIn("under construction", construction["description"])
        self.assertNotIn("Payroll", construction["description"])
        self.assertFalse(info["is_campus"])

    def test_manual_candidates_preserve_metadata(self):
        for source in (cityfeet, loopnet):
            info = dict(agent="Taylor Reed", address=MAIN, price="$1000/MO", spaces=[], is_campus=True,
                        campus_addresses=[MAIN, "340 E Palm Ln, Phoenix, AZ"])
            with patch.object(source, "fetch_broker_info", return_value=info), \
                    patch.object(source.browser, "stop_requested", return_value=False):
                row, = source.candidates_from_urls(["https://example.org/detail"])["candidates"]
                self.assertTrue(row["detail_loaded"] and row["is_campus"])
                self.assertEqual(row["campus_addresses"], info["campus_addresses"])


class PublicContactReplay(unittest.TestCase):
    def test_plain_contact_button_labels_keep_bound_links(self):
        for labels in ("Phone\nEmail", "602-555-0101\nEmail", "Call\nDirect\nMobile\nE-mail", "Phone:\nEmail:"):
            with self.subTest(labels=labels):
                card = dict(name="Jane Doe", text=f"Jane Doe\n{labels}",
                            links=["tel:6025550101", "mailto:jane.doe@cbre.com"])
                contact = loopnet._broker_contact([card])
                self.assertEqual(contact["phone"].replace("-", ""), "6025550101")
                self.assertEqual(contact["email"], "jane.doe@cbre.com")

    def test_unknown_second_person_ends_original_card_even_for_unscoped_links(self):
        for label in ("John Smith", "Call John Smith", "Phone\nAssistant", "Assistant: John Smith",
                      "Request Details", "Email\nYour Message", "Direct\nFirst Name"):
            with self.subTest(label=label):
                contact = loopnet._broker_contact([dict(name="Jane Doe",
                    text=f"Jane Doe\n{label}\n602-555-0111\nother@example.org",
                    links=["tel:602-555-0111", "mailto:other@example.org"])])
                self.assertEqual((contact["phone"], contact["email"]), ("", ""))

    def test_form_fields_never_become_agent_email(self):
        text = "Jane Doe\nOffice: 602-555-0112\nFirst Name\nLast Name\nEmail\nclient@example.org"
        contact = cityfeet._broker_contact([dict(name="Jane Doe", text=text, links=["mailto:client@example.org"])])
        self.assertEqual((contact["phone"], contact["email"]), ("602-555-0112", ""))

    def test_call_button_is_not_a_phone(self):
        result = cityfeet.parse_detail_text(CITY_HEADER + "Taylor Reed\n Call\nExample Realty\n"
                                            "First Name\nLast Name\nPhone\nEmail\nYour Message")
        self.assertEqual((result["agent"], result["phone"], result["email"]), ("Taylor Reed", "", ""))

    def test_visible_direct_contact_is_bound_to_one_person(self):
        row = loopnet._broker_contact([
            dict(name="Taylor Reed", text="Direct: (205) 555-0101\nEmail: taylor@example.org"),
            dict(name="Dana Reed", text="Mobile: (205) 555-0102")])
        self.assertEqual((row["agent"], row["phone"], row["email"]),
                         ("Taylor Reed", "(205) 555-0101", "taylor@example.org"))
        ambiguous = loopnet._broker_contact([dict(name="Taylor Reed", text="205-555-0101\n205-555-0102")])
        self.assertFalse(ambiguous["phone"])
