"""Offline coverage for LoopNet and CityFeet navigation, rendering and access errors."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import tests
from server import browser
from server.steps import cityfeet, loopnet


class ListingBrowserTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(browser, "_note_profile"))

    def test_worker_reuses_edge_context_and_honors_project_proxy(self):
        state = SimpleNamespace(pw=Mock(), context=None, ns="_w3")
        launch = state.pw.chromium.launch_persistent_context
        self.enterContext(patch.object(browser, "_tls", state))
        self.enterContext(patch.object(browser.config, "CHROME_PROFILE_DIR", Path("data/chrome_profile")))
        self.enterContext(patch.object(browser.config, "PROXY_URL", "http://proxy.example.org:1234"))
        browser.new_listing_page()
        browser.new_listing_page()
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0], str(Path("data/edge_profile_listings_w3")))
        self.assertEqual(launch.call_args.kwargs["channel"], "msedge")
        self.assertEqual(launch.call_args.kwargs["proxy"]["server"], "http://proxy.example.org:1234")
        self.assertEqual(launch.return_value.new_page.call_count, 2)
        browser.close_current()
        launch.return_value.close.assert_called_once()

    def test_fallback_only_when_edge_not_installed(self):
        missing = RuntimeError("Chromium distribution 'msedge' is not found")
        with patch.object(browser, "new_page_in", side_effect=[missing, "chrome"]) as new:
            self.assertEqual(browser.new_listing_page(), "chrome")
            self.assertEqual(new.call_args_list, [call("edge_profile_listings", standard_edge=True),
                                                  call("chrome_profile_feeds")])
        with patch.object(browser, "new_page_in", side_effect=RuntimeError("profile locked")) as new:
            with self.assertRaises(RuntimeError):
                browser.new_listing_page()
            new.assert_called_once()


class ListingAccessTests(unittest.TestCase):
    def setUp(self):
        self.page = Mock(url="https://www.loopnet.com/search/?sk=private")
        self.page.title.return_value = "Birmingham, AL"
        self.page.goto.return_value.status = 200
        self.open = self.enterContext(patch.object(browser, "new_listing_page", return_value=self.page))
        self.enterContext(patch.object(browser, "shot", return_value="search.png"))
        self.enterContext(patch.object(browser, "stop_requested", return_value=False))
        self.enterContext(patch.object(loopnet, "_throttle"))
        self.block = self.enterContext(patch.object(loopnet, "_record_block"))

    def search(self, feed, number=1, redirect=None):
        self.page.url = redirect or (loopnet._search_url("Birmingham", "AL", 0, 2000, number)
                                     if feed is loopnet else cityfeet._list_url("Birmingham", "AL", number))
        self.page.url += "&sk=private" if "?" in self.page.url else "?sk=private"
        return feed.search_candidates("Birmingham", "AL", 0, 2000, page=number)

    def test_cityfeet_state_is_part_of_every_page(self):
        self.assertEqual(cityfeet._list_url("Antioch", "CA", 1),
                         "https://www.cityfeet.com/cont/antioch-ca/office-space-for-lease")
        self.assertEqual(cityfeet._list_url("Santa Maria", "CA", 2),
                         "https://www.cityfeet.com/cont/santa-maria-ca/office-space-for-lease?pgnum=2")
        self.assertNotEqual(cityfeet._list_url("Antioch", "TN", 1),
                            cityfeet._list_url("Antioch", "CA", 1))

    def test_loopnet_neighbor_does_not_consume_limit(self):
        self.page.url = loopnet._search_url("Nashville", "TN", 0, 6023, 1)
        cards = [{"text": addr, "url": f"https://www.loopnet.com/Listing/Example/{i}/"}
                 for i, addr in enumerate(["111 Westwood Pl, Brentwood, TN 37027",
                                           "2504 Bransford Ave, Nashville, TN 37204"])]
        with patch.object(loopnet.listing_access, "search_page", return_value=(cards, {})), \
                patch.object(loopnet, "_parse_total_pages", return_value=2), \
                patch.object(loopnet.paginate, "check", return_value={}):
            result = loopnet.search_candidates("Nashville", "TN", 0, 6023, limit=1)
            self.assertEqual([c["address"] for c in result["candidates"]], [cards[1]["text"]])
            cards.pop()
            self.assertTrue(loopnet.search_candidates("Nashville", "TN", 0, 6023)["filtered"])

    def test_cityfeet_neighborhood_after_zip(self):
        header = "3731 Sunset Ln\nAntioch, CA 94509  Pittsburg/Antioch"
        expected = "3731 Sunset Ln, Antioch, CA 94509"
        self.assertEqual(cityfeet._parse_card(header)["address"], expected)
        detail = cityfeet.parse_detail_text(header + "\n$420 - $1,441 USD/MO\nProperty Details")
        self.assertEqual(detail["address"], expected)
        self.assertFalse(detail["unverified_address"])
        self.assertFalse(cityfeet._listing_address(header + "\n200 Main St\nAntioch, CA 94509"))
        self.assertFalse(cityfeet._listing_address(header + "  Ste 200"))

    def test_http_denial_and_rate_limit_do_not_retry_or_read_cards(self):
        for feed in (loopnet, cityfeet):
            for status in (401, 403, 429):
                with self.subTest(feed=feed.__name__, status=status):
                    self.page.reset_mock()
                    self.page.goto.return_value.status = status
                    result = self.search(feed, 2)
                    self.assertTrue(result["blocked"])
                    self.assertIn(str(status), result["message"])
                    self.assertNotIn("private", result["message"])
                    self.assertNotIn("IP", result["message"])
                    self.assertFalse(result.get("not_found"))
                    self.assertEqual(result["screenshot"], "search.png")
                    self.page.goto.assert_called_once()
                    self.page.evaluate.assert_not_called()
                    self.page.close.assert_called_once()

    def test_visible_denial_on_http_success(self):
        self.page.evaluate.return_value = "Access Denied\nReference #18"
        result = self.search(loopnet)
        self.assertTrue(result["blocked"])
        self.assertEqual(result["http_status"], 200)
        self.block.assert_called_once()
        self.page.goto.assert_called_once()

    def test_404_is_distinct_from_server_error(self):
        for feed in (cityfeet, loopnet):
            self.page.goto.return_value.status = 404
            self.assertTrue(self.search(feed, 2)["not_found"])
            self.page.goto.return_value.status = 503
            result = self.search(feed, 2)
            self.assertFalse(result.get("not_found"))
            self.assertFalse(result.get("blocked"))
            self.assertEqual(result["status"], "fail")

    def test_loading_is_not_an_empty_last_page(self):
        self.page.evaluate.return_value = ""
        for feed in (cityfeet, loopnet):
            result = self.search(feed, 2)
            self.assertEqual(result["status"], "fail")
            self.assertFalse(result.get("not_found") or result.get("empty"))

    def test_confirmed_no_results(self):
        self.page.evaluate.side_effect = lambda js: "No results found" if "body?" in js else []
        result = self.search(cityfeet)
        self.assertTrue(result["empty"])
        self.assertEqual(result["status"], "warn")

    def test_client_redirect_and_delayed_cards(self):
        for feed in (cityfeet, loopnet):
            with self.subTest(feed=feed.__name__):
                self.page.reset_mock()
                self.page.title.side_effect = [RuntimeError("Execution context was destroyed"),
                                               "Loading"] + ["Birmingham"] * 8
                text = ("201 Beacon Pky W" + ("\n" if feed is cityfeet else ", ") +
                        "Birmingham, AL 35209\n300 SF")
                path = "/Listing/" if feed is loopnet else "/cont/listing/"
                card = {"url": feed._BASE + path + "one/1/", "text": text}
                second = {"url": feed._BASE + path + "two/2/", "text": text.replace("201", "202")}
                cards = iter([[{"url": "", "text": "Loading…"}], [{"url": "", "text": text}],
                              [card], [card, second], [card, second]])
                def evaluate(js):
                    if js in (loopnet._LIKING_JS, cityfeet._CARDS_JS):
                        return next(cards)
                    if js == cityfeet._PAGES_JS:
                        return 3
                    if "pagination__range" in js:
                        return "Page 1 of 3"
                    return ""
                self.page.evaluate.side_effect = evaluate
                result = self.search(feed)
                self.assertEqual(result["status"], "pass", result)
                self.assertEqual(result["total_pages"], 3)
                self.assertEqual(len(result["candidates"]), 2)
                self.assertEqual(result["candidates"][0]["address"], "201 Beacon Pky W, Birmingham, AL 35209")
                self.page.goto.assert_called_once()
                self.assertEqual(self.page.wait_for_timeout.call_count, 5)

    def test_homepage_recommendations_are_not_search_results(self):
        card = {"url": cityfeet._BASE + "/cont/listing/one/cs123",
                "text": "201 Beacon Pky W\nBirmingham, AL 35209"}
        self.page.evaluate.side_effect = lambda js: [card] if js == cityfeet._CARDS_JS else ""
        result = self.search(cityfeet, redirect=cityfeet._BASE + "/")
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["candidates"], [])
        self.assertNotIn("private", result["message"])

    def test_stopping_during_render_stops_polling(self):
        self.page.evaluate.return_value = ""
        with patch.object(browser, "stop_requested", side_effect=[False, False, False, True]):
            result = self.search(loopnet)
        self.assertIn("终止", result["message"])
        self.page.close.assert_called_once()

    def test_manual_loopnet_rejection_stops_on_current_link(self):
        self.page.goto.return_value.status = 403
        result = loopnet.candidates_from_urls([loopnet._BASE + "/Listing/1/",
                                              loopnet._BASE + "/Listing/2/"])
        self.assertTrue(result["blocked"])
        self.page.evaluate.assert_not_called()
        self.page.goto.assert_called_once()

    def test_startup_and_navigation_failures_do_not_expose_session_parameters(self):
        self.open.side_effect = RuntimeError("launch --proxy-server=private")
        result = self.search(loopnet)
        self.assertEqual(result["status"], "fail")
        self.assertNotIn("private", result["message"])
        self.open.side_effect = None
        self.page.goto.side_effect = RuntimeError("net::ERR_TIMED_OUT /?sk=private")
        result = self.search(cityfeet)
        self.assertIn("ERR_TIMED_OUT", result["message"])
        self.assertNotIn("private", result["message"])
        self.page.close.assert_called_once()

    def test_rejected_detail_is_not_parsed(self):
        self.page.goto.return_value.status = 403
        detail = cityfeet.fetch_broker_info("https://www.cityfeet.com/cont/listing/example/")
        self.assertTrue(detail["blocked"])
        self.assertEqual(detail["spaces"], [])
        self.page.evaluate.assert_not_called()

    def test_other_callers_still_receive_page(self):
        self.assertIs(browser.goto_retry(self.page, "https://example.org"), self.page)
        self.page.wait_for_timeout.assert_called_once_with(4000)
