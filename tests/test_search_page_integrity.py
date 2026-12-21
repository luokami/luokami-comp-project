"""Offline replay of search-page loading, count and quote edge cases."""
import json
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import cbre, commercialcafe as cafe, commercialsearch as search, crexi, officespace


class SearchPageIntegrity(unittest.TestCase):
    def setUp(self):
        self.pg = Mock(url="https://www.commercialsearch.com/office/us/az/mesa/")
        self.pg.goto.return_value = None
        self.body = "Loading..."
        self.cards = []
        self.pg.evaluate.side_effect = self.read
        self.enterContext(patch.object(cafe.browser, "new_page_in", return_value=self.pg))
        self.enterContext(patch.object(cafe.browser, "safe_close"))
        self.navigate = self.enterContext(patch.object(cafe.browser, "goto_retry", return_value=None))
        self.enterContext(patch.object(cafe.browser, "shot", return_value=""))
        self.enterContext(patch.object(cafe, "_wait_challenge"))
        self.enterContext(patch.object(cbre, "_apply_office_filter"))

    def read(self, script, *args):
        if script == "() => document.body.innerText":
            return self.body
        if script in (cafe._CARDS_JS, cbre._CARDS_JS, officespace._CARDS_JS):
            return self.cards
        if script in (cafe._PAGES_JS, officespace._PAGES_JS):
            return {"current": 1, "maxPage": 5}
        return False

    def assert_incomplete(self, result):
        self.assertEqual(result["status"], "fail", result)
        self.assertFalse(result.get("not_found") or result.get("last_page"))
        self.assertIsNone(result.get("page_ok"))
        self.assertEqual(result["total_pages"], 0)

    def test_loading_is_not_the_end_even_with_stale_page_marker(self):
        for feed in (cbre, cafe, officespace, search):
            with self.subTest(feed=feed):
                result = feed.search_candidates("Mesa", "AZ", 0, 9000, page=6)
                self.assert_incomplete(result)
                self.assertEqual(result["retryable"], feed is not search)

    def test_explicit_empty_results(self):
        self.body = "No matching results"
        for feed in (cbre, cafe, officespace, search):
            with self.subTest(feed=feed):
                result = feed.search_candidates("Mesa", "AZ", 0, 9000, page=1)
                self.assertTrue(result.get("not_found"), result)
                self.assertFalse(result.get("retryable"))

    def test_access_denial_stops_before_any_reload(self):
        self.pg.goto.return_value = self.navigate.return_value = Mock(status=429)
        for feed in (cbre, cafe, officespace, search):
            with self.subTest(feed=feed):
                self.navigate.reset_mock()
                result = feed.search_candidates("Mesa", "AZ", 0, 9000, page=2)
                self.assert_incomplete(result)
                self.assertTrue(result["blocked"])
                self.assertFalse(result.get("retryable"))
                self.assertLessEqual(self.navigate.call_count, 1)
                self.pg.reload.assert_not_called()

    def test_server_error_overrides_empty_results_text(self):
        self.body = "No matching results"
        self.pg.goto.return_value = self.navigate.return_value = Mock(status=503)
        for feed in (cbre, cafe, officespace, search):
            with self.subTest(feed=feed):
                self.assert_incomplete(feed.search_candidates("Mesa", "AZ", 0, 9000, page=2))

    def test_cbre_rerender_on_page_six(self):
        card = {"url": "https://www.cbre.com/properties/details/US-123/mesa",
                "text": "Office For Lease\n123 Example St\nMesa, AZ 85201\n1,250 sqft"}
        states = iter([[], [], [card]])

        def read(script, *args):
            if script == cbre._CARDS_JS:
                return next(states, [card])
            return self.read(script, *args)

        self.pg.evaluate.side_effect = read
        with patch.object(cbre, "_open", return_value=True):
            result = cbre.search_candidates("Mesa", "AZ", 0, 9000, page=6)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(len(result["candidates"]), 1)

    def test_last_frame_alone_does_not_prove_a_complete_page(self):
        card = {"url": "https://www.cbre.com/properties/details/US-123/mesa",
                "text": "Office For Lease\n123 Example St\nMesa, AZ 85201\n1,250 sqft"}
        states = iter([[]] * 10 + [[card]])
        self.pg.evaluate.side_effect = lambda js: next(states) if js == cbre._CARDS_JS else "0 Results"
        with patch.object(cbre, "_open", return_value=True):
            self.assert_incomplete(cbre.search_candidates("Mesa", "AZ", 0, 9000, page=6))
        card["url"] = "https://www.commercialsearch.com/commercial-property/us/az/mesa/ex/"
        self.pg.evaluate.side_effect = [[]] * 7 + [[card]]
        self.assertFalse(search._read_cards(self.pg, set()))

    def test_commercialsearch_rechecks_same_page_without_navigating(self):
        card = {"url": "https://www.commercialsearch.com/commercial-property/us/az/mesa/ex/",
                "text": "123 Example St, Mesa, AZ 85201"}
        with patch.object(search, "_read_cards", side_effect=[{}, {"ex": card}]):
            result = search.search_candidates("Mesa", "AZ", 0, 9000)
        self.assertEqual(result["status"], "pass")
        self.navigate.assert_called_once()

    def test_empty_notice_cannot_override_cards_or_script_errors(self):
        self.body = "No matching results"
        url = "https://www.commercialsearch.com/commercial-property/us/az/mesa/ex/"
        for text in ("Loading...", "123 Example St, Mesa, AZ 85201"):
            self.cards = [{"url": url, "text": text}]
            self.assert_incomplete(search.search_candidates("Mesa", "AZ", 0, 9000))

        def read(script):
            if script == cafe._CARDS_JS:
                raise RuntimeError("private data")
            return self.read(script)

        self.pg.evaluate.side_effect = read
        result = search.search_candidates("Mesa", "AZ", 0, 9000)
        self.assert_incomplete(result)
        self.assertIn("脚本读取失败", result["message"])
        self.assertNotIn("private data", result["message"])


class CrexiIntegrity(unittest.TestCase):
    def test_same_state_neighbor_does_not_consume_limit(self):
        cards = [{"address": [{"stateCode": "AZ", "fullAddress": addr}]}
                 for addr in ["123 Main St, Tempe, AZ 85281", "456 Center St, Mesa, AZ 85201"]]
        with patch.object(crexi, "_api_page"), patch.object(crexi, "_api_search", return_value={
                "status": 200, "text": json.dumps({"items": cards, "totalCount": 2})}):
            result = crexi.search_candidates("Mesa", "AZ", 0, 9000, limit=1)
        self.assertEqual([c["address"] for c in result["candidates"]], ["456 Center St, Mesa, AZ 85201"])

    def api(self, data, page=2):
        with patch.object(crexi, "_api_page"), patch.object(crexi, "_api_search", return_value={
                "status": 200, "text": json.dumps(data)}):
            return crexi.search_candidates("Mesa", "AZ", 0, 9000, page=page)

    def test_missing_or_contradictory_totals_cannot_shorten_search(self):
        for data in ({"items": [], "totalCount": 180}, {"items": []}, {"totalCount": 0},
                     {"items": [], "totalCount": 0}, {"items": [], "totalCount": "unknown"},
                     {"items": [None]}, {"items": [{}]}, {"items": [{"address": []}]}):
            with self.subTest(data=data):
                result = self.api(data)
                self.assertEqual(result["status"], "fail")
                self.assertTrue(result["retryable"])
                self.assertFalse(result.get("not_found"))
                self.assertEqual(result["total_pages"], 0)
        self.assertTrue(self.api({"items": [], "totalCount": 0}, page=1)["not_found"])
        self.assertTrue(self.api({"items": [], "totalCount": 60})["not_found"])
        outside = {"address": [{"stateCode": "CA", "fullAddress": "123 Example St, Vista, CA"}]}
        self.assertTrue(self.api({"items": [outside], "totalCount": 61})["filtered"])

    def test_api_denial_does_not_reload_or_try_html(self):
        pg = Mock()
        pg.evaluate.return_value = {"status": 403}
        with patch.object(crexi, "_api_page", return_value=pg), patch.object(
                crexi, "_search_candidates_html") as fallback, patch.object(crexi.browser, "goto_retry") as reload:
            self.assertTrue(crexi.search_candidates("Mesa", "AZ", 0, 9000)["blocked"])
        fallback.assert_not_called()
        reload.assert_not_called()
        pg.evaluate.assert_called_once()

    def test_api_ranges_are_evidence_not_exact_rent(self):
        for key, unit in (("perSqftAnnual", "/SF/YR"), ("perSqftMonthly", "/SF/MO"),
                          ("totalMonthly", "/MO")):
            with self.subTest(key=key):
                card = crexi._candidate_from_item({"leaseRateRange": {key + "Min": 25, key + "Max": 30}})
                self.assertEqual(card["raw_price"], "$25–$30" + unit)
                self.assertFalse(card["price"] or card["undisclosed"])
                self.assertTrue(card["price_uncertain"])
        card = crexi._candidate_from_item({
            "leaseRateRange": {"perSqftAnnualMin": 25, "perSqftAnnualMax": 30},
            "leaseDetails": [{"rentableSqft": 600, "leaseRate": {"totalMonthly": 1250}}],
        })
        self.assertEqual(card["spaces"][0]["monthly"], 1250)
        self.assertNotIn("$25–$30", card["raw_price"])
