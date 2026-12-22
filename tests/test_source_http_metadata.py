"""离线重放各站的导航响应，不读取真实配置或业务数据库。"""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import tests
from server import browser
from server.steps import cbre, cityfeet, commercialcafe, commercialsearch, listing_access, loopnet, officespace


class SourceHttpMetadataTests(unittest.TestCase):
    DETAILS = {
        loopnet: "https://www.loopnet.com/Listing/Example/123/",
        cityfeet: "https://www.cityfeet.com/cont/listing/example/",
        commercialcafe: "https://www.commercialcafe.com/commercial-property/us/az/mesa/example/",
        commercialsearch: "https://www.commercialsearch.com/commercial-property/us/az/mesa/example/",
        officespace: "https://www.officespace.com/az/mesa/123456-example",
        cbre: "https://www.cbre.com/properties/details/US-123/example",
    }

    def setUp(self):
        self.page = Mock()
        self.enterContext(patch.object(browser, "new_page_in", return_value=self.page))
        self.enterContext(patch.object(browser, "new_listing_page", return_value=self.page))
        self.enterContext(patch.object(browser, "shot", return_value=""))
        self.enterContext(patch.object(browser, "stop_requested", return_value=False))
        self.enterContext(patch.object(loopnet, "_throttle"))
        self.enterContext(patch.object(loopnet, "_record_block"))

    def test_denials_are_classified_before_waiting_for_body_or_parsing_redirects(self):
        self.page.url = "https://example.invalid/gone"
        self.page.wait_for_load_state.side_effect = TimeoutError("body never arrived")
        for feed, link in self.DETAILS.items():
            for status in (401, 403, 429):
                retry = "Wed, 21 Oct 2015 07:28:00 GMT" if status == 429 else "75"
                self.page.goto.return_value = SimpleNamespace(status=status, headers={"Retry-After": retry})
                for detail in (False, True):
                    with self.subTest(feed=feed.__name__, detail=detail, status=status):
                        self.page.reset_mock()
                        result = (feed.fetch_broker_info(link) if detail else
                                  feed.search_candidates("Mesa", "AZ", 0, 2000))
                        self.assertTrue(result.get("blocked"), result)
                        self.assertEqual((result["http_status"], result["retry_after"]), (status, retry))
                        self.assertEqual(bool(result.get("auth_required")), status == 401)
                        self.assertFalse(result.get("not_found") or result.get("gone") or result.get("empty"))
                        self.page.goto.assert_called_once()
                        self.assertEqual(self.page.goto.call_args.kwargs["wait_until"], "commit")
                        self.page.wait_for_load_state.assert_not_called()
                        self.page.evaluate.assert_not_called()
                        self.page.reload.assert_not_called()
                        self.page.close.assert_called_once()

    def test_cbre_denial_on_reload_is_terminal_for_the_current_read(self):
        self.page.goto.return_value = SimpleNamespace(status=200)
        self.page.evaluate.return_value = False
        self.page.reload.return_value = SimpleNamespace(status=403, headers={"retry-after": "120"})
        result = cbre.fetch_broker_info(self.DETAILS[cbre])
        self.assertEqual((result["http_status"], result["retry_after"]), (403, "120"))
        self.page.reload.assert_called_once()
        self.assertEqual(self.page.reload.call_args.kwargs["wait_until"], "commit")
        self.page.wait_for_load_state.assert_called_once()

    def test_commercialsearch_click_only_observes_the_main_document(self):
        self.page.url = "https://www.commercialsearch.com/office/us/az/mesa/"
        self.page.goto.return_value = SimpleNamespace(status=200)
        self.page.title.return_value = "Mesa offices"
        card = {"url": self.DETAILS[commercialsearch], "text": "123 Main St, Mesa, AZ 85201"}
        def render(script, *args):
            if script == commercialcafe._PAGES_JS:
                return {"current": 1, "maxPage": 2}
            if script == commercialsearch._NEXT_JS:
                observe = self.page.on.call_args.args[1]
                for frame, navigation, delay in ((self.page.main_frame, True, "75"), (Mock(), True, "5"),
                                                  (self.page.main_frame, False, "10")):
                    response = Mock(status=403, headers={"retry-after": delay}, frame=frame, url=self.page.url)
                    response.request.is_navigation_request.return_value = navigation
                    observe(response)
                return "next"
            return ""
        self.page.evaluate.side_effect = render
        with patch.object(commercialsearch, "_read_cards", return_value={"card": card}) as read:
            result = commercialsearch.search_candidates("Mesa", "AZ", 0, 2000, page=2)
        self.assertEqual((result["http_status"], result["retry_after"]), (403, "75"))
        read.assert_called_once()
        self.page.goto.assert_called_once()

    def test_navigation_exception_with_proxy_status_is_not_a_site_rejection(self):
        self.page.goto.side_effect = RuntimeError("CONNECT HTTP 403 net::ERR_TUNNEL_CONNECTION_FAILED ?key=private")
        with patch.object(browser, "interruptible_sleep"), patch.object(browser, "note_navigation_error", return_value=True), \
                patch.object(cbre, "note_navigation_error", return_value=True):
            for feed in self.DETAILS:
                with self.subTest(feed=feed.__name__):
                    result = feed.search_candidates("Mesa", "AZ", 0, 2000)
                    self.assertNotIn("http_status", result)
                    self.assertFalse(result.get("blocked"))
                    self.assertNotIn("private", result["message"])
                    self.assertNotIn("403", result["message"])

    def test_auth_or_human_verification_and_network_errors_are_distinct(self):
        for fields, flag in ((dict(status=403, headers={"cf-mitigated": "challenge"}), "requires_verification"),
                             (dict(status=403, url="https://example.org/login?token=private"), "auth_required")):
            result = listing_access.check_response("Site", SimpleNamespace(**fields))
            self.assertTrue(result[flag])
            self.assertNotIn("private", str(result))
        for body, flag in (("Verify you are human", "requires_verification"),
                           ("Please sign in to continue", "auth_required")):
            result = listing_access.check_access("Site", 200, "", body)
            self.assertTrue(result[flag])
            self.assertNotIn("http_status", result)
        failure = listing_access.navigation_error("Site", RuntimeError("CONNECT 403 net::ERR_TUNNEL_CONNECTION_FAILED"))
        self.assertNotIn("http_status", failure)
        self.assertNotIn("403", failure["message"])
        self.assertNotIn("blocked", failure)

    def test_success_keeps_render_wait_and_missing_headers_keep_status(self):
        self.page.goto.return_value = SimpleNamespace(status=200)
        listing_access.open_page(self.page, "https://example.org", client=browser, wait=1500)
        self.page.wait_for_load_state.assert_called_once()
        self.assertEqual(self.page.wait_for_load_state.call_args.args[0], "domcontentloaded")
        self.page.wait_for_timeout.assert_called_once_with(1500)
        self.assertEqual(listing_access.response_fields(SimpleNamespace(status=403)), {"http_status": 403})
        self.assertEqual(listing_access.detail_error("Site", SimpleNamespace(status=410)),
                         {"gone": True, "http_status": 410})
