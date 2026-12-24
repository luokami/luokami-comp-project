"""CBRE 列表离线回放。卡片文字取自任务 9aaeb4fd 的 Orange 截图，主键为测试值。"""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import tests
from server.steps import cbre


class CbreListHealthTests(unittest.TestCase):
    def setUp(self):
        self.pg = Mock()
        self.enterContext(patch.object(cbre.browser, "new_page_in", return_value=self.pg))
        self.enterContext(patch.object(cbre.browser, "safe_close"))
        self.enterContext(patch.object(cbre.browser, "stop_requested", return_value=False))
        self.enterContext(patch.object(cbre.card_capture, "shot", return_value=""))
        self.pg.goto.return_value = SimpleNamespace(status=200)
        self.pg.evaluate.side_effect = self.evaluate
        self.heading = "135 Properties for Lease in or near Orange, CA, USA"
        self.cards = [
            {"url": "https://www.cbre.com/properties/details/US-SMPL-1/first",
             "text": "Office For Sale/Lease\n4175 East La Palma Avenue\nAnaheim, CA 92807\n"
                     "2,777 - 15,297 sqft\nContact Broker For Pricing"},
            {"url": "https://www.cbre.com/properties/details/US-SMPL-2/second",
             "text": "Office For Lease\nSand Dollar Financial Plaza\n1240 South State College Boulevard\n"
                     "Anaheim, CA 92806\n559 - 41,186 sqft\nContact Broker For Pricing"},
        ]
        self.pg.on.side_effect = lambda name, cb: self.listeners.update({name: cb})
        self.listeners = {}
        self.pg.wait_for_function.side_effect = lambda *a, **kw: self.respond()

    def respond(self, *, empty=False, status=200):
        url = ("https://www.cbre.com/listings-api/propertylistings/query"
               "?Common.UsageType=Office&Common.Aspects=isLetting&PageSize=24&Page=1")
        request = SimpleNamespace(url=url)
        docs = [] if empty else [{"Common.PrimaryKey": f"US-SMPL-{n}"} for n in (1, 2)]
        payload = {"DocumentCount": 0 if empty else 135, "Documents": [docs]}
        response = SimpleNamespace(status=status, url=url, request=request,
                                   headers={"content-type": "application/json"}, json=lambda: payload)
        self.listeners["response"](response)
        self.listeners["requestfinished"](request)

    def evaluate(self, js):
        if js == cbre._CARDS_JS:
            return [dict(c) for c in self.cards]
        if js == "() => document.body.innerText":
            return self.heading
        return False

    def search(self, city="Anaheim"):
        return cbre.search_candidates(city, "CA", 0, 5000)

    def test_verified_nearby_page_does_not_wait_for_nonexistent_local_card(self):
        result = self.search("Orange")
        self.assertEqual(result["outside_city"], 2)
        self.assertTrue(result["filtered"])
        self.assertFalse(result["candidates"] or result.get("not_found") or result["last_page"])
        self.assertEqual(self.pg.wait_for_timeout.call_count, 2)

    def test_unrelated_heading_keeps_grace_period(self):
        self.heading = self.heading.replace("Orange", "West Orange")
        self.assertTrue(self.search("Orange")["filtered"])
        self.assertEqual(self.pg.wait_for_timeout.call_count, 18)

    def test_link_shell_must_not_hide_second_address(self):
        original = self.cards[1]["text"]
        self.cards[1]["text"] = ""
        def render(ms):
            if self.pg.wait_for_timeout.call_count == 4:
                self.cards[1]["text"] = original
        self.pg.wait_for_timeout.side_effect = render
        result = self.search()
        self.assertEqual([c["listing_url"] for c in result["candidates"]], [c["url"] for c in self.cards])
        self.assertTrue(all(c["price_uncertain"] and not c["price"] for c in result["candidates"]))
        self.assertFalse(result.get("skipped_count"))

    def test_permanently_missing_address_does_not_hold_ready_card(self):
        self.cards[1]["text"] = ""
        result = self.search()
        self.assertEqual(len(result["candidates"]), 1)
        self.assertEqual(result["skipped_count"], 1)
        self.assertEqual(self.pg.wait_for_timeout.call_count, 6)

    def test_empty_initial_dom_does_not_reload_matched_query(self):
        cards, self.cards = self.cards, []
        def render(ms):
            self.cards = cards
        self.pg.wait_for_timeout.side_effect = render
        self.assertEqual(len(self.search()["candidates"]), 2)
        self.pg.reload.assert_not_called()
        self.pg.get_by_role.assert_not_called()

    def test_empty_query_with_old_local_cards_waits_for_same_page_update(self):
        self.pg.wait_for_function.side_effect = lambda *a, **kw: self.respond(empty=True)
        def update(ms):
            if self.pg.wait_for_timeout.call_count == 4:
                self.respond()
        self.pg.wait_for_timeout.side_effect = update
        self.assertEqual(len(self.search()["candidates"]), 2)
        self.pg.reload.assert_not_called()

    def test_late_denial_wins_over_stale_local_cards(self):
        self.pg.wait_for_function.side_effect = lambda *a, **kw: self.respond(empty=True)
        def update(ms):
            if self.pg.wait_for_timeout.call_count == 4:
                self.respond(status=403)
        self.pg.wait_for_timeout.side_effect = update
        result = self.search()
        self.assertTrue(result["blocked"])
        self.assertEqual(result["http_status"], 403)
        self.assertFalse(result["candidates"])
