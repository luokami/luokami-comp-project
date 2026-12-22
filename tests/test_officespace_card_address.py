"""Regression checks for OfficeSpace map targets, isolated from the live database."""
import unittest

import tests
from server.steps import officespace as office


def parse(path, text):
    return office._parse_card(text, "https://www.officespace.com/ca/irvine/" + path, "Irvine", "CA")


class CardAddressTests(unittest.TestCase):
    def test_explicit_card_use_is_available_before_detail_fetch(self):
        base = "90 Discovery\n1 Space\n$1,200/MO\n"
        self.assertEqual(parse("391301-90-discovery", base + "Retail")["office_status"], "exclude")
        self.assertEqual(parse("391301-90-discovery", base + "Office")["office_status"], "office")
        self.assertEqual(parse("391301-90-discovery", base + "Office / Retail")["office_status"], "review")
        self.assertEqual(parse("391301-90-discovery", base + "Nearby retail and restaurants")["office_status"], "unknown")

    def test_suffixless_street_before_joined_space_count(self):
        card = parse("391301-90-discovery",
                     "90 Discovery3 Spaces, 1 - 10 pplContact usThe Exchange is not just a place to work")
        self.assertEqual(card["address"], "90 Discovery, Irvine, CA")
        self.assertEqual(card["area"], "1–10 PPL")

    def test_parkway_and_suite_before_building_name(self):
        text = ("Premier Workspaces\n\n15615 Alton Parkway (PLM) Suite 450, Spectrum Court\n\n"
                "2 Spaces, 1 - 5 ppl\n\nFrom $95\n/MO")
        for code in ("(plm)", "%28plm%29"):
            card = parse(f"2235145-15615-alton-parkway-{code}-suite-450", text)
            self.assertEqual(card["address"], "15615 Alton Parkway Suite 450, Irvine, CA")
            self.assertEqual(card["area"], "1–5 PPL")

    def test_number_only_slug_uses_the_card_address(self):
        card = parse("2459937-17322", "WorkWell\n\n17322, Murphy Avenue\n\n1 Space, 4 ppl\nFrom $525\n/MO")
        self.assertEqual(card["address"], "17322 Murphy Avenue, Irvine, CA")

    def test_description_capacity_and_suite_are_not_addresses(self):
        for path, text in [
            ("391301-90-discovery", "3 Spaces, 1 - 10 pplContact usThe Exchange is not just a place"),
            ("391301-90-discovery", "91 Discovery3 Spaces, 1 - 10 ppl"),
            ("391301-90-discovery", "Contact us\n90 Discovery"),
            ("123456-450", "1 Space\nFrom $150\nLocated close to 450 Spectrum Court"),
            ("123456-15615", "Suite 450, Spectrum Court\n2 Spaces, 1 - 5 ppl"),
        ]:
            with self.subTest(path=path, text=text):
                self.assertEqual(parse(path, text)["address"], "")

    def test_address_with_known_suffix_keeps_suite_and_strips_floor(self):
        card = parse("123456-123-bay-way-2nd-floor-suite-300", "123 Bay Way\n1 Space")
        self.assertEqual(card["address"], "123 Bay Way Suite 300, Irvine, CA")
