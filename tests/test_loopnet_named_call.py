"""LoopNet 详情页具名直线的离线回放。"""
import unittest

from server.steps import loopnet


def card(name="Taylor Reed", phone="(615) 555-0100"):
    return f"{name}\n Call {name} {phone}  Contact {name} Contact\n"


class NamedCallTests(unittest.TestCase):
    def test_named_call_uses_name_without_card_title(self):
        text = "\nLeasing Agent\n" + card().replace("Taylor Reed\n", "Taylor Reed, Executive Director\n")
        self.assertEqual(loopnet._leasing_contact(text)["agent"], "Taylor Reed")
        self.assertFalse(loopnet._leasing_contact(text.replace("Executive Director", "Dana Reed"))["phone"])

    def test_duplicate_card_and_separate_request_number(self):
        text = ("100 Main St, Nashville, TN 37204\nLeasing Agent\nOwner\nHighlights\n"
                "Leasing Agent\nExample Company\n" + card() * 2 +
                "About the Owner\n" + card("Dana Reed") + "Request Details\n(615) 555-0101\n")
        info = loopnet.parse_detail_text(text)
        self.assertEqual((info["agent"], info["phone"], info["email"]),
                         ("Taylor Reed", "(615) 555-0100", ""))

    def test_reject_ambiguous_or_unscoped_calls(self):
        for value in (card().replace("Contact Taylor", "Contact Dana"),
                      card().replace("Taylor Reed\n", "Dana Reed\n"),
                      card("Example Realty"), card(phone="(615) ***-0100"),
                      card() + card("Dana Reed"), card() + card(phone="615-555-0102"),
                      "Request Details\n" + card()):
            with self.subTest(value=value):
                self.assertFalse(loopnet._leasing_contact("Leasing Team\n" + value)["phone"])
        self.assertFalse(loopnet._leasing_contact(card())["phone"])
