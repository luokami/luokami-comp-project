"""只用合成截图和伪造的模型响应，不启动浏览器或请求外部服务。"""
from io import BytesIO
import json
import unittest
from unittest.mock import patch

from PIL import Image

import tests
from server import card_screen as screen


def card(number=21, use="Retail For Lease", **fields):
    url = f"https://www.cityfeet.com/cont/listing/main/{number}"
    buf = BytesIO()
    Image.new("RGB", (250, 90), (number, 170, 200)).save(buf, "JPEG")
    return dict(address=f"{number} Main St, Austin, TX 78701", source="cityfeet", listing_url=url,
                _screen_card=dict(url=url, text=f"{number} Main St\nAustin, TX 78701\n{use}",
                                  image=buf.getvalue()), **fields)


def answer(index=1, number=21, **fields):
    return dict({"id": index, "street": f"{number} Main St", "decision": "exclude",
                 "confidence": .98, "evidence": "Retail For Lease"}, **fields)


class ScreenTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.multiple(screen.config, DEEPSEEK_API_KEY="test",
                                         DEEPSEEK_BASE_URL="https://test.invalid",
                                         DEEPSEEK_VISION_MODEL="deepseek-v4.1-flash"))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network")))
        self.chat = self.enterContext(patch.object(screen.deepseek_client, "_chat_content"))

    def run_cards(self, cards, rows):
        self.chat.return_value = json.dumps({"cards": rows})
        return screen.screen(cards, lambda: False)

    def test_skip_office_and_uncertain_suite_scope(self):
        self.assertFalse(screen.eligible(card(use="Office")))
        for text in ("Suites 101 & 102", "Suite 101\nSuite 102", "Spaces Available: 3",
                     "2 Available Spaces", "Ste 105", "Space #101"):
            self.assertFalse(screen.eligible(card(use="Retail For Lease\n" + text)))
        for total in (2, "3", "unknown", 0):
            self.assertFalse(screen.eligible(card(spaces_total=total)))
        self.assertFalse(screen.eligible(card(use="Property Type: Retail", spaces_total=1)))

    def test_one_call_reorders_and_preserves_unsubmitted_positions(self):
        rows = [answer(2, 23, decision="office", evidence="Office"), answer()]
        batch = [card(), card(22, "Contact for pricing"), card(23, "Office")]
        self.assertEqual(self.run_cards(batch, rows), ["exclude", "unknown", "office"])
        self.chat.assert_called_once()
        args, kwargs = self.chat.call_args
        self.assertTrue(kwargs["street_selection"])
        self.assertEqual(len([v for v in args[0] if v["type"] == "image_url"]), 2)
        self.assertNotIn("cityfeet.com", str(args))
        self.assertNotIn("Main St", str(args))

    def test_limit_does_not_split_or_call_again(self):
        cards = [card(i) for i in range(1, 10)]
        self.assertEqual(self.run_cards(cards, [answer(i, i) for i in range(1, 7)]),
                         ["exclude"]*6 + ["unknown"]*3)
        self.chat.assert_called_once()

    def test_page_limit_and_independent_batch_ids(self):
        cards = [card(i) for i in range(1, 15)]
        self.chat.side_effect = [json.dumps({"cards": [answer(i, start+i) for i in range(6, 0, -1)]})
                                 for start in (0, 6)]
        self.assertEqual(screen.screen_batches(cards, lambda: False), ["exclude"]*12 + ["unknown"]*2)
        self.assertEqual(self.chat.call_count, 2)
        for call in self.chat.call_args_list:
            self.assertEqual(sum(item["type"] == "image_url" for item in call.args[0]), 6)

    def test_batch_failure_keeps_candidates_and_other_group_can_finish(self):
        cards = [card(i) for i in range(1, 8)]
        self.chat.side_effect = [RuntimeError("unavailable"), json.dumps({"cards": [answer(1, 7)]})]
        self.assertEqual(screen.screen_batches(cards, lambda: False), ["unknown"]*6 + ["exclude"])

    def test_stop_while_first_request_inflight_abandons_page(self):
        cards = [card(i) for i in range(1, 8)]
        self.chat.return_value = json.dumps({"cards": [answer(i, i) for i in range(1, 7)]})
        self.assertEqual(screen.screen_batches(cards, lambda: self.chat.called), ["unknown"]*7)
        self.chat.assert_called_once()

    def test_explicit_lease_labels_need_the_exact_labelled_line(self):
        for line in ("For Lease: Retail", "Space Type – Restaurant", "Industrial | For Rent",
                     "Warehouse Space Available For Lease", "Showroom For Sublease",
                     "Property Use: Auto Repair", "Retail Space — For Lease", "Self-Storage For Lease"):
            with self.subTest(line=line):
                self.assertTrue(screen.eligible(card(use=line)))
                self.assertEqual(self.run_cards([card(use=line)], [answer(evidence=line)]), ["exclude"])
        item = card(use="Retail\n$500\nRetail Space — For Lease")
        self.assertEqual(self.run_cards([item], [answer(evidence="Retail")]), ["unknown"])
        for extra in ("Office options", "Suite B", "Adjacent Retail", "Mixed-Use", "Flex Space"):
            self.assertFalse(screen.eligible(card(use="For Lease: Retail\n" + extra)))
        self.assertFalse(screen.eligible(card(use="Property Use: Auto Repair", spaces_total=1)))
        self.assertFalse(screen.eligible(card(use="Space Use: Retail\nRetail Space\n#101")))
        self.assertFalse(screen.eligible(card(use="Space Type: Retail\nSpace Available: 2")))

    def test_conflicts_and_weak_evidence_never_exclude(self):
        for text in ("Retail/Office For Lease", "Retail For Lease\nPrivate Office", "Retail For Lease\nFlex",
                     "Nearby retail", "Warehouse", "Retail For Lease\n10 Spaces Available",
                     "Retail For Lease\nMixed Use", "Retail For Lease\nWarehouse"):
            with self.subTest(text=text):
                self.assertEqual(self.run_cards([card(use=text)], [answer()]), ["unknown"])
        for metadata in (dict(use_type="Office"), dict(property_type="Retail/Office"),
                         dict(spaces=[{"use_type": "Office"}]), dict(shared_gallery=True),
                         dict(is_campus=True), dict(office_status="review")):
            self.assertFalse(screen.eligible(card(**metadata)))

    def test_non_diagnostic_image_or_mismatched_card_no_call(self):
        for key, value in (("url", "https://www.cityfeet.com/cont/listing/main/23"),
                           ("text", "121 Main St\nRetail For Lease"), ("image", b"bad"),
                           ("text", "21 Main St\nDallas, TX 75201\nRetail For Lease"),
                           ("image", b"x"*300000)):
            item = card()
            item["_screen_card"][key] = value
            self.assertEqual(self.run_cards([item], [answer()]), ["unknown"])
        self.assertFalse(screen.eligible({**card(), "source": "loopnet"}))
        self.chat.assert_not_called()

    def test_only_labelled_standalone_field_is_actionable(self):
        for text, expected in (("Retail", "unknown"), ("Retail\nFor Lease", "exclude"),
                               ("Property Type:\nRetail", "exclude"), ("Nearby\nRetail", "unknown")):
            self.assertEqual(self.run_cards([card(use=text)], [answer(evidence="Retail")]), [expected])

    def test_model_must_repeat_correct_street_and_whole_use_line(self):
        for values in (dict(confidence=True), dict(confidence=.94), dict(confidence=2),
                       dict(evidence="Retail"), dict(evidence="Office"), dict(street="121 Main St"),
                       dict(decision="office"), dict(decision="pass"), dict(id=True)):
            self.assertEqual(self.run_cards([card()], [answer(**values)]), ["unknown"])

    def test_missing_duplicate_and_invalid_ids_invalidate_batch(self):
        for rows in ([answer()], [answer(), answer()], [answer(), None], [answer(), answer(3, 22)]):
            self.assertEqual(self.run_cards([card(), card(22)], rows), ["unknown"]*2)

    def test_stop_and_missing_configuration(self):
        self.assertEqual(screen.screen([card()], lambda: True), ["unknown"])
        for key, value in (("DEEPSEEK_API_KEY", ""), ("DEEPSEEK_VISION_MODEL", "other")):
            with patch.object(screen.config, key, value):
                self.assertEqual(self.run_cards([card()], [answer()]), ["unknown"])
        self.chat.assert_not_called()

    def test_unknown_after_cancellation_or_transport_and_json_errors(self):
        for reply in (RuntimeError("secret"), "{", '{"cards":null}'):
            self.chat.side_effect = [reply]
            self.assertEqual(screen.screen([card()], lambda: False), ["unknown"])
        self.chat.side_effect = None
        self.chat.return_value = json.dumps({"cards": [answer()]})
        checks = iter([False, False, True])
        self.assertEqual(screen.screen([card()], lambda: next(checks)), ["unknown"])
