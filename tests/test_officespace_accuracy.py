"""Offline OfficeSpace card, detail, pagination and broker regression cases."""
import json
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import officespace as office


URL = "https://www.officespace.com/al/birmingham/1234567-3075-john-hawkins-pkwy"
ADDRESS = "3075 John Hawkins Pkwy, Birmingham, AL 35244"


class EmbeddedOfficeContact(unittest.TestCase):
    @staticmethod
    def card(**changes):
        return {"id": 42, "name": "Avery Reed", "company": {"name": "Example Realty"},
                "phone": {"phone": "(205) 555-0123", "extension": "61"}, **changes}

    def page(self, agents, **changes):
        listing = {"id": 1234567, "address": ADDRESS, "building_path": URL.split(".com")[1],
                   "agents": agents, **changes}
        payload = '1c:' + json.dumps(["$", "$L1f", None, {"list": listing}])
        split = len(payload) // 2
        return "".join("<script>self.__next_f.push([1," + json.dumps(part) + "])</script>"
                       for part in (payload[:split], payload[split:]))

    def test_flight_chunks_match_only_target_and_dedupe(self):
        page = self.page([self.card(id=11, name="Someone Else")], id=1234568)
        page += self.page([self.card(), self.card()])
        row = office.embedded_contact(page, URL, "Avery Reed（Your name）")
        self.assertEqual(row, {"address": ADDRESS, "agent": "Avery Reed（Example Realty）",
                               "phone": "(205) 555-0123 x61", "email": ""})
        self.assertFalse(office.embedded_contact(page, URL.replace("officespace.com", "example.com")))
        for changes in ({"id": 1234568}, {"building_path": "/ca/example/1234568-street"}, {"off_market": True}):
            self.assertFalse(office.embedded_contact(self.page([self.card()], **changes), URL))
        self.assertFalse(office.embedded_contact(page[:-32], URL))
        self.assertFalse(office.embedded_contact(page.replace("script>", "div>"), URL))

    def test_reject_identity_conflicts_hidden_numbers_and_platform_emails(self):
        page = self.page([self.card(), self.card(id=45, company={"name": "Other Realty"})])
        for name in ("", "Avery Reed", "Avery Reed（Third Realty）", "Avery Cole"):
            self.assertEqual(office.embedded_contact(page, URL, name), {"identity_conflict": True})
        self.assertTrue(office.embedded_contact(page, URL, "Avery Reed（Example Realty）")["phone"])
        for phone in ("888-273-0423", "***-***-0123", ""):
            page = self.page([self.card(phone=phone, email="support@officespace.com")])
            self.assertFalse(office.embedded_contact(page, URL))

    def test_fetch_reads_same_page_when_only_inquiry_form_visible(self):
        page = Mock(url=URL)
        page.content.return_value = self.page([self.card()])
        page.evaluate.return_value = {"text": ADDRESS + "\nSize\n500 SF\nPrice\n$700/MO\nYour name"}
        with patch.object(office.browser, "new_page_in", return_value=page), \
                patch.object(office.browser, "goto_retry"), patch.object(office.browser, "safe_close"):
            info = office.fetch_broker_info(URL)
        self.assertEqual(info["phone"], "(205) 555-0123 x61")
        self.assertEqual(info["agent"], "Avery Reed（Example Realty）")
        self.assertEqual(info["spaces"][0]["monthly"], 700)

    def test_fetch_never_keeps_ambiguous_or_disagreeing_visible_contact(self):
        page = Mock(url=URL)
        other = self.card(id=45, company={"name": "Other Realty"}, phone="205-555-0199")
        for agents in ([self.card(), other], [self.card()]):
            page.content.return_value = self.page(agents)
            for links in (["tel:205-555-0199"], ["tel:205-555-0199", "mailto:avery@example.org"]):
                page.evaluate.return_value = {
                    "text": ADDRESS + "\nSize\n500 SF\nPrice\n$700/MO\nContact an expert\nAvery Reed",
                    "contacts": [{"name": "Avery Reed", "links": links}]}
                with self.subTest(agents=len(agents), links=links), \
                        patch.object(office.browser, "new_page_in", return_value=page), \
                        patch.object(office.browser, "goto_retry"), patch.object(office.browser, "safe_close"):
                    info = office.fetch_broker_info(URL)
                    self.assertTrue(info.get("identity_conflict"))
                    self.assertFalse(info["phone"] or info["email"] or info.get("profile_url"))
                    self.assertEqual(info["spaces"][0]["monthly"], 700)


class OfficeParsing(unittest.TestCase):
    def test_short_link_retains_street_direction_and_suite(self):
        url = "https://www.officespace.com/tn/nashville/2341303-209"
        text = "560 Flex by Cummins Station\n209, 10th Avenue South Suite 560\n1 Space, 6 - 20 ppl"
        card = office._parse_card(text, url, "Nashville", "TN")
        self.assertEqual(card["address"], "209 10th Avenue South Suite 560, Nashville, TN")
        joined = office._parse_card(text.replace("\n1 Space", "1 Space"), url, "Nashville", "TN")
        self.assertEqual(joined["address"], "209 10th Avenue South, Nashville, TN")

    def test_single_conference_room_only_discloses_capacity(self):
        text = ("1 Space Available\nConference Room\nMeeting Space\nCan fit*\n6 - 20 PPL\n"
                "Price\nContact us\n*OfficeSpace.com is suggesting 1 person = 125 SF.")
        row = office._detail_fields({"text": text})
        self.assertEqual(row["area"], "6–20 PPL")
        self.assertFalse(row["price"])
        self.assertFalse(office._detail_fields({"text": text.replace("1 Space", "2 Spaces")})["area"])

    def test_capacity_without_a_table_preserves_range_and_unit(self):
        for text, label in [("1 Space,6 PPL", "6 PPL"), ("1 Space, 1 - 25 PPL", "1–25 PPL"),
                            ("1 Space, 1,500 PPL", "")]:
            self.assertEqual(office._parse_card(text, URL, "Birmingham", "AL")["area"], label)
            self.assertEqual(office._detail_fields({"text": text})["area"], label)
        info = office._detail_fields({"text": "Suite 101\nSize\n1,800 SF\nCan fit*\n1 - 7 PPL\n"
                                      "Price\n$1,700/MO\nSuite 102\n500 SF\n$600/MO"})
        self.assertEqual([(s["size"], s["capacity"]) for s in info["spaces"]],
                         [("1800", "1–7"), ("500", "")])

    def test_people_note_is_not_a_membership_area(self):
        for note in ("*OfficeSpace.com is suggesting 1 person = 125 SF.",
                     "* OfficeSpace.com is suggesting 1 person = 125 SF.",
                     "Based on a calculation of 1 person = 125 SF."):
            info = office._detail_fields({"text": "Coworking Membership\nPrice\n$1,170/MO\n" + note})
            self.assertFalse(info["area"])
            self.assertFalse(any(s.get("size") for s in info["spaces"]))

    def test_area_and_people_are_independent(self):
        for raw, expected in (("1，500", "1500"), ("1 500", "1500"), ("1，50", "")):
            body = f"1 Space Available\nSuite A\nSize\n{raw} SF\nCan fit*\n1 – 12 PPL\nPrice\n$2/SF/MO"
            unit, = office._detail_fields({"text": body})["spaces"]
            self.assertEqual((unit["size"], unit["capacity"]), (expected, "1–12"))
            self.assertEqual(unit["monthly"], 3000 if expected else None)
            loose, = office._detail_fields({"text": f"Suite 201\n{raw} SF\n$2/SF/MO"})["spaces"]
            self.assertEqual(loose["size"], expected)

    def test_no_capacity_from_adjacent_room_or_footer(self):
        body = ("2 Spaces Available\nSuite A\nSize\n550 SF\nCan fit*\n1 - 5 PPL\nPrice\n$820/MO\n"
                "Suite B\nSize\n125 SF\nPrice\n$810/MO\n*OfficeSpace.com is suggesting 1 person = 125 SF.")
        rows = office._detail_fields({"text": body})["spaces"]
        self.assertEqual([(s["size"], s["capacity"]) for s in rows], [("550", "1–5"), ("125", "")])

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
