"""离线复现跨城预取时的 CBRE 短页、过期卡片与延迟筛选栏。"""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import cbre


class CbreRollingTests(unittest.TestCase):
    def setUp(self):
        self.pg = Mock()
        self.enterContext(patch.object(cbre.browser, "new_page_in", return_value=self.pg))
        self.enterContext(patch.object(cbre.browser, "safe_close"))
        self.enterContext(patch.object(cbre.browser, "stop_requested", return_value=False))
        self.enterContext(patch.object(cbre.card_capture, "shot", return_value=""))
        self.enterContext(patch.object(cbre, "_open", side_effect=self.open_page))
        self.pg.evaluate.side_effect = lambda js: self.cards if js == cbre._CARDS_JS else "Office for lease"
        self.cards = [dict(url=f"https://www.cbre.com/properties/details/US-SMPL-{n}/mesa",
                           text=f"Office For Lease\n{n} Example St\nMesa, AZ 85201\n1,250 sqft")
                      for n in (101, 102)]
        self.payload = {"DocumentCount": 26, "Documents": [[
            {"Common.PrimaryKey": f"US-SMPL-{n}"} for n in (101, 102)]]}
        self.direct = True

    def open_page(self, *args, query, **kwargs):
        self.query = query
        if self.direct:
            self.respond()
        return True

    def respond(self, page=2, status=200):
        url = ("https://www.cbre.com/listings-api/propertylistings/query"
               f"?Common.UsageType=Office&Common.Aspects=isLetting&PageSize=24&Page={page}")
        request = SimpleNamespace(url=url)
        response = SimpleNamespace(status=status, request=request, url=url,
                                   headers={"content-type": "application/json"}, json=lambda: self.payload)
        self.query["finished_requests"].append(request)
        cbre._observe_query(response, self.query)

    def search(self):
        return cbre.search_candidates("Mesa", "AZ", 0, 5000, page=2)

    def test_verified_last_page_counts_before_locality_filter(self):
        self.cards[1]["text"] = self.cards[1]["text"].replace("Mesa", "Phoenix")
        result = self.search()
        self.assertTrue(result["last_page"])
        self.assertEqual(len(result["candidates"]), 1)
        self.assertEqual(result["outside_city"], 1)
        self.assertEqual(len(result["page_ids"]), 2)

    def test_short_page_alone_or_conflicting_counts_do_not_prove_end(self):
        for total in (None, 27, 48, "26"):
            self.payload["DocumentCount"] = total
            with self.subTest(total=total):
                self.assertFalse(self.search()["last_page"])
        self.payload.update(DocumentCount=26, totalCount=27)
        self.assertFalse(self.search()["last_page"])

    def test_stale_cards_with_empty_response_remain_unfinished(self):
        self.payload = {"DocumentCount": 13, "Documents": [[]]}
        result = self.search()
        self.assertEqual(result["status"], "fail")
        self.assertFalse(result.get("not_found") or result.get("last_page") or result.get("candidates"))
        self.assertIn("旧挂牌", result["message"])
        self.assertNotIn("0/0", result["message"])

    def test_incomplete_render_never_finishes_page(self):
        self.cards[1]["url"] = self.cards[1]["url"].replace("102", "999")
        result = self.search()
        self.assertEqual(result["status"], "warn")
        self.assertEqual(result["missing_cards"], 1)
        self.assertEqual([c["listing_url"] for c in result["candidates"]], [self.cards[0]["url"]])
        self.assertIn("1/2", result["message"])
        self.assertFalse(result.get("last_page"))

    def test_partial_22_of_24_with_unrelated_cards(self):
        self.payload = {"DocumentCount": 48, "Documents": [[
            {"Common.PrimaryKey": f"US-SMPL-{n}"} for n in range(101, 125)]]}
        self.cards = [dict(url=f"https://www.cbre.com/properties/details/US-SMPL-{n}/mesa",
                           text=f"Office For Lease\n{n} Example St\nMesa, AZ 85201\n1,250 sqft")
                      for n in range(99, 123)]
        result = self.search()
        self.assertEqual(result["missing_cards"], 2)
        self.assertEqual([c["listing_url"] for c in result["candidates"]], [c["url"] for c in self.cards[2:]])
        self.assertFalse(result["last_page"])

    def test_delayed_matching_response_avoids_duplicate_action(self):
        self.direct = False
        self.pg.get_by_role.return_value.first.is_visible.return_value = False
        self.pg.get_by_text.return_value.first.is_visible.return_value = False
        def delayed(ms):
            if ms == 250:
                self.respond()
        self.pg.wait_for_timeout.side_effect = delayed
        self.assertTrue(self.search()["last_page"])
        self.pg.get_by_text.return_value.first.click.assert_not_called()
        self.pg.goto.assert_not_called()

    def test_timeout_only_reuses_same_page_and_respects_denial(self):
        self.direct = False
        for page, status in ((2, 200), (1, 200), (2, 403)):
            def late(**kwargs):
                self.respond(page, status)
                raise TimeoutError
            self.pg.get_by_role.return_value.first.click.side_effect = late
            result = self.search()
            with self.subTest(page=page, status=status):
                if page == 2 and status == 200:
                    self.assertTrue(result["last_page"])
                else:
                    self.assertEqual(result["status"], "fail")
                    self.assertFalse(result.get("last_page"))
                    if status == 403:
                        self.assertTrue(result["blocked"])
                        self.assertEqual(result["http_status"], 403)

    def test_blocked_body_does_not_trigger_filter(self):
        self.direct = False
        self.pg.evaluate.side_effect = lambda _: "Access Denied"
        result = self.search()
        self.assertTrue(result["blocked"])
        self.pg.get_by_role.assert_not_called()

    def test_missing_filter_has_bounded_wait_without_click_or_reload(self):
        self.direct = False
        self.pg.get_by_role.return_value.first.is_visible.return_value = False
        self.pg.get_by_text.return_value.first.is_visible.return_value = False
        result = self.search()
        self.assertIn("Office 筛选控件", result["message"])
        self.assertTrue(result["retryable"])
        self.assertEqual(self.pg.wait_for_timeout.call_count, 32)
        self.pg.get_by_text.return_value.first.click.assert_not_called()
        self.pg.reload.assert_not_called()
