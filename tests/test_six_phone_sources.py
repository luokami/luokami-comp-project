import json
import unittest
from unittest.mock import Mock

from server.steps import cbre, cityfeet, commercialcafe, commercialsearch, crexi, loopnet
from server.steps.listing_phone import supplement_phone


class PhoneAttributionTests(unittest.TestCase):
    def test_cbre_california_license_between_name_and_number(self):
        lines = ["Associated Contacts", "Taylor Reed", "Lic: 01234567", "602 555 0100",
                 "taylor@example.org", "TR", "Name*"]
        self.assertEqual(cbre._associated_contacts(lines), [
            dict(name="Taylor Reed", phone="602 555 0100", email="taylor@example.org")])
        for label in ("Lic: 0123456", "01234567", "Office: 01234567", "Lic: 01234567 other"):
            self.assertFalse(cbre._associated_contacts([*lines[:2], label, *lines[3:]]))

    def test_shared_dom_cards_conflict_or_keep_one_intact_card(self):
        first = dict(name="Taylor Reed", links=["tel:6025550100"])
        for parse in (loopnet._broker_contact, cityfeet._broker_contact,
                      lambda cards: commercialcafe._broker_fields("", cards),
                      lambda cards: commercialsearch._detail_fields(dict(body="Contacts\nTaylor Reed", contacts=cards))):
            for other in (dict(first, name="Dana West"), dict(first, links=["tel:6025550199"])):
                row = parse([first, other])
                self.assertTrue(row.get("identity_conflict"))
                self.assertFalse(row["phone"] or row["email"])
            row = parse([first, first, dict(first, links=["mailto:taylor@example.org"])])
            self.assertEqual((row["phone"], row["email"]), ("6025550100", ""))

    def test_cbre_same_name_conflicts_block_history_and_do_not_merge(self):
        card = {"name": "Taylor Reed", "phone": "6025550100", "email": "taylor@example.org"}
        for change in (dict(phone="6025550101"), dict(email="other@example.org")):
            info = cbre._contact_fields([], [card, dict(card, **change)])
            self.assertTrue(info["identity_conflict"])
            self.assertFalse(info["contact_verified_card"] or info["contacts"] or info["phone"] or info["email"])
        for duplicate in (dict(card, phone="+1 (602) 555-0100", email="TAYLOR@example.org"),
                          dict(card, email=""), dict(card, phone="")):
            info = cbre._contact_fields([], [card, duplicate])
            self.assertFalse(info.get("identity_conflict"))
            self.assertEqual(info["contacts"], [card])
            self.assertTrue(info["contact_verified_card"])

    def test_cbre_business_park_and_title_not_person(self):
        self.assertFalse(cbre._person_like("Vernon Business Park"))
        self.assertTrue(cbre._person_like("Grace Park"))
        lines = ["Crystal Springs", "20 Main Street", "Phoenix, AZ 85004", "Get in touch",
                 "Crystal Springs", "Taylor Reed"]
        fields = cbre._contact_fields(lines, [{"name": "Crystal Springs", "phone": "6025550100", "email": ""}])
        self.assertEqual((fields["agent"], fields["phone"]), ("Taylor Reed", ""))

    def test_crexi_conflicts_do_not_pick_first_phone(self):
        row = {"name": "Taylor Reed", "phone": "6025550100"}
        self.assertFalse(crexi._broker_contact([dict(row, phoneNumber="6025550101")])["phone"])
        self.assertFalse(crexi._broker_contact([row, dict(row, name="Dana West")])["phone"])
        repeated = dict(row, phoneNumber="(602) 555-0100")
        self.assertTrue(crexi._broker_contact([repeated])["phone"])

    def test_commercial_sites_duplicate_mobile_card_and_conflicts(self):
        name = "Taylor Reed"
        company = "Lee & Associates - Los Angeles – Downtown"
        body = f"100 Main St, Phoenix, AZ 85004\nContacts\n{name}\n{company}\nContact Broker"
        cards = [dict(name=name), dict(name=name, text=company, links=["tel:6025550100"])]
        for site in (commercialcafe, commercialsearch):
            fields = site._detail_fields(dict(body=body, contacts=cards))
            self.assertEqual((fields["agent"], fields["phone"]), (f"{name}（{company}）", "6025550100"))
            for extra in (dict(name=name, text="Another Realty", links=["tel:6025550100"]),
                          dict(name=name, links=["tel:6025550101"])):
                self.assertFalse(site._detail_fields(dict(body=body, contacts=cards + [extra]))["phone"])

    def test_loopnet_multiline_common_number_and_cityfeet_form_label(self):
        lines = "Leasing Team\nCall Taylor Reed\n6025550100\nContact Taylor Reed\n"
        self.assertEqual(loopnet._leasing_contact(lines)["phone"], "6025550100")
        self.assertFalse(loopnet._leasing_contact(lines + lines.split("\n", 1)[1].replace("Taylor Reed", "Dana West"))["phone"])
        form = "First Name\n6025550100\nFirst Name\nLast Name\nPhone\nEmail\nYour Message"
        self.assertFalse(cityfeet._form_contact(form.splitlines())["phone"])

    def test_json_ld_must_match_listing_and_person(self):
        url = "https://www.crexi.com/lease/properties/123/test"
        person = {"@type": "Person", "name": "Taylor Reed", "telephone": "6025550100"}
        page = Mock(url=url)

        def read(people, link=url, **extra):
            node = {"@type": "RealEstateListing", "url": link, "broker": people}
            page.locator.return_value.all_text_contents.return_value = [json.dumps({"@graph": [node]})]
            info = dict(agent="Taylor Reed（Example Realty）", address="100 Main St, Phoenix, AZ", phone="")
            info.update(extra)
            supplement_phone(page, url, info)
            return info["phone"]

        self.assertEqual(read(person), "6025550100")
        self.assertEqual(read(person, phone="6025550101"), "6025550101")
        self.assertFalse(read(person, link=url.replace("123", "124")))
        self.assertFalse(read(dict(person, worksFor={"name": "Other Realty"})))
        self.assertFalse(read([person, dict(person, telephone="6025550102")]))
        self.assertFalse(read([person, dict(person, name="Dana West")]))
        self.assertFalse(read(dict(person, telephone="8882730423")))
        self.assertFalse(read(dict(person, name="Dana West")))
        self.assertFalse(read(dict(person, **{"@type": "Organization"})))
