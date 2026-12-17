"""Offline OfficeSpace card, detail, pagination and broker regression cases."""
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import officespace as office


URL = "https://www.officespace.com/al/birmingham/1234567-3075-john-hawkins-pkwy"
ADDRESS = "3075 John Hawkins Pkwy, Birmingham, AL 35244"


class OfficeParsing(unittest.TestCase):
    def test_card_keeps_exact_area_and_does_not_use_starting_rent(self):
        result = office._parse_card(
            "1 Space, 1 - 18 ppl | (2,250 SF) From $3,375/MO", URL, "Birmingham", "AL")
        self.assertEqual(result["area"], "2250")
        self.assertEqual(result["area_ppl"], 18)
        self.assertEqual(result["address"], "3075 John Hawkins Pkwy, Birmingham, AL")
        self.assertTrue(result["price_uncertain"])

    def test_two_named_suites_never_share_quotes_or_areas(self):
        data = office._detail_fields({"text": ADDRESS + """
Suite A
Size
2,250 SF
Price
Call for price
Unit 301
Size
900 SF
Price
$20/SF/YR
Suite 302 | 1,250 SF | $1.5/SF/MO
Nearby Listings
Suite 400
15,000 SF
$100/MO"""})
        self.assertEqual([(s["name"], s["size"], s["monthly"]) for s in data["spaces"]],
                         [("Suite A", "2250", None), ("Unit 301", "900", 1500),
                          ("Suite 302", "1250", 1875)])
        self.assertTrue(data["price_uncertain"])

    def test_unpriced_room_cannot_take_the_next_floor_or_named_suite_rate(self):
        for boundary in ("Suite East", "2nd Floor", "Floor 3", "Ground Floor"):
            with self.subTest(boundary=boundary):
                terms = f"Suite A\nSize\n500 SF\n{boundary}\nLease Rate\n$24/SF/YR"
                spaces = office._detail_fields({"text": terms})["spaces"]
                self.assertEqual(len(spaces), 2)
                self.assertFalse(any(s["monthly"] for s in spaces))
        space, = office._detail_fields({"text": "Suite 101 500 SF $1,200/MO"})["spaces"]
        self.assertEqual((space["name"], space["size"], space["monthly"]), ("Suite 101", "500", 1200))

    def test_other_city_must_not_be_relabelled(self):
        self.assertFalse(office._parse_card("1 Space", URL, "Nashville", "TN")["address"])

    def test_area_range_capacity_building_and_charges_never_become_rentable_area_or_rent(self):
        for body in ("Price\n$18/SF/YR\nSize\n500 - 1,400 SF",
                     "Price\n$18/SF/YR\nAvailable Space\nup to 2,250 SF",
                     "Price\n$18/SF/YR\n1 Space, 6 - 20 PPL",
                     "Price\n$18/SF/YR\nProperty Size\n50,000 SF",
                     "Price\n$18/SF/YR\nSize\n11 SF",
                     "Size\n500 SF\nCAM\n$6/SF/YR",
                     "Size\n500 SF\nPrice\n$125/MO per desk",
                     "Size\n500 SF\nPrice\n$650/MO and up",
                     "Size\n500 SF\nPrice\n$650/MO+",
                     "2 Spaces\n500 SF\n$800/MO",
                     "Size\n2,250 SF\nPrice\n$1,200 - $1,600/MO",
                     "Size\n500 SF\nPrice\nN/A\nSize\nN/A\nPrice\n$18/SF/YR",
                     "Price\n$0/MO\nSize\n2,250 SF"):
            with self.subTest(body=body):
                data = office._detail_fields({"text": body})
                self.assertTrue(data["price_uncertain"])
                self.assertFalse(any(s["monthly"] for s in data["spaces"]))

    def test_public_contact_must_match_the_listing_broker(self):
        data = office._detail_fields({
            "text": ADDRESS + "\nContact an expert\nAvery Reed\nExample Realty\nSimilar Listings\nSomeone Else",
            "phone": "205-555-0199", "email": "first@example.org",
            "contacts": [
                {"name": "Someone Else", "links": ["tel:205-555-0199"]},
                {"name": "Avery Reed", "links": ["tel:205-555-0111", "mailto:avery@example.org"]},
            ]})
        self.assertEqual((data["agent"], data["phone"], data["email"]),
                         ("Avery Reed（Example Realty）", "205-555-0111", "avery@example.org"))

    def test_detail_rejects_redirects_and_search_fallback(self):
        page = Mock(url=URL)
        with patch.object(office.browser, "new_page_in", return_value=page), \
                patch.object(office.browser, "goto_retry"), patch.object(office.browser, "safe_close"):
            for target in (URL.replace("1234567", "12345678"), URL.replace("officespace.com", "example.org"),
                           "https://www.officespace.com/al/birmingham"):
                page.url = target
                page.evaluate.return_value = {"text": ADDRESS + "\nSize\n500 SF\nPrice\n$700/MO"}
                info = office.fetch_broker_info(URL)
                self.assertTrue(info["gone"])
                self.assertFalse(info["spaces"])
            page.url = URL + "?id=12"
            self.assertEqual(office.fetch_broker_info(URL)["spaces"][0]["monthly"], 700)

    def test_virtual_panel_keeps_cards_removed_from_dom(self):
        page = Mock()
        cards = iter([
            [{"url": URL, "text": "first"}],
            [{"url": URL + "?ref=map", "text": "first more"},
             {"url": URL.replace("1234567", "1234568"), "text": "second"}],
            [{"url": URL.replace("1234567", "1234569"), "text": "third"}],
        ])
        page.evaluate.side_effect = lambda js: next(cards) if js == office._CARDS_JS else True
        collected = office._collect_cards(page, 3)
        self.assertEqual(list(collected), ["1234567", "1234568", "1234569"])
        self.assertEqual(collected["1234567"]["text"], "first more")

    def test_scrollable_list_can_extend_past_forty_listings(self):
        page = Mock()
        screens = [[{"url": URL.replace("1234567", str(i)), "text": str(i)}
                    for i in range(start, start + 5)] for start in range(1000, 1050, 5)]
        remaining = iter(screens)
        page.evaluate.side_effect = lambda js: next(remaining, screens[-1]) if js == office._CARDS_JS else False
        found = office._collect_cards(page, None)
        self.assertEqual(len(found), 50)
        self.assertEqual(found["1049"]["text"], "1049")
