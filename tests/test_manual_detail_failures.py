"""Manual link errors stay local to one detail read. No browser or network."""
import unittest
from unittest.mock import Mock, call, patch

import tests
from server import browser, pipeline, store
from server.steps import cbre, crexi, listing_access, officespace
from tests import test_listing_pipeline as fixtures


URLS = [f"https://www.crexi.com/lease/properties/{n}" for n in range(1, 5)]
CARD = {"address": "123 Example St, Birmingham, AL 35203", "price": "$1200/MO", "screenshot": "card.png"}
BUDGET = "读取重试预算已用尽，当前页面待重试"


class ManualDetailsTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(browser, "stop_requested", return_value=False))

    def test_crexi_keeps_valid_cards_around_timeout_and_missing_address(self):
        fetch = Mock(side_effect=[CARD, TimeoutError("private"), {"price": "$900/MO"}, CARD])
        result = crexi.candidates_from_urls(URLS, fetch_detail=fetch)
        self.assertEqual([c["listing_url"] for c in result["candidates"]], [URLS[0], URLS[3]])
        self.assertEqual(result["candidates"][0]["_preloaded_detail"], CARD)
        self.assertEqual(result["screenshot"], "card.png")
        self.assertEqual(result["failed_count"], 1)
        self.assertEqual(result["errors"][0]["index"], 2)
        self.assertIn("读取超时", result["message"])
        self.assertNotIn("private", str(result))
        self.assertEqual(fetch.call_args_list, [call(url, screenshot=i == 0) for i, url in enumerate(URLS)])

    def test_denial_still_stops_source_and_keeps_earlier_candidates_and_errors(self):
        for flag in ({"http_status": 403}, {"auth_required": True}, {"requires_verification": True},
                     {"http_status": 429}, {"blocked": True}):
            with self.subTest(flag=flag):
                fetch = Mock(side_effect=[CARD, TimeoutError(), flag, CARD])
                result = crexi.candidates_from_urls(URLS, fetch_detail=fetch)
                self.assertTrue(result["blocked"])
                self.assertEqual(result["status"], "fail")
                self.assertEqual(len(result["candidates"]), 1)
                self.assertEqual(result["failed_count"], 1)
                self.assertEqual(fetch.call_count, 3)
                self.assertNotIn("retryable", result)

    def test_feed_wrappers_preserve_failed_reads_instead_of_reporting_missing_quotes(self):
        for feed in (crexi, cbre, officespace):
            for cards in ([], [CARD]):
                with self.subTest(feed=feed.__name__, count=len(cards)):
                    fetch = Mock(side_effect=[*cards, RuntimeError(BUDGET)])
                    result = feed.candidates_from_urls(URLS[:len(cards) + 1], fetch_detail=fetch)
                    self.assertEqual(result["status"], "pass" if cards else "warn")
                    self.assertEqual(len(result["candidates"]), len(cards))
                    self.assertTrue(result["retryable"])
                    self.assertIn("读取重试预算已用尽", result["message"])

    def test_redacted_exception_and_structured_read_failure(self):
        fetch = Mock(side_effect=[KeyError("https://private?token=secret"),
                                  {"status": "fail", "retryable": True, "message": "secret"}])
        result = listing_access.manual_details(URLS[:2], fetch, client=browser)
        self.assertEqual(result["failed_count"], 2)
        self.assertIn("KeyError", result["message"])
        self.assertNotIn("secret", str(result))
        self.assertNotIn("private", str(result))

    def test_stop_and_process_interrupts_are_not_retries(self):
        for interrupt in (KeyboardInterrupt, SystemExit):
            with self.assertRaises(interrupt):
                listing_access.manual_details(URLS, Mock(side_effect=interrupt), client=browser)
        fetch = Mock(side_effect=browser.ReadDeadlineExceeded("已停止"))
        browser.stop_requested.side_effect = [False, True]
        result = listing_access.manual_details(URLS, fetch, client=browser)
        self.assertTrue(result["cancelled"])
        self.assertNotIn("retryable", result)
        fetch.assert_called_once()


class ManualTaskTests(unittest.TestCase):
    def test_exhausted_manual_crexi_link_finishes_without_rejection_or_traceback(self):
        fixtures.ListingPipelineTests.setUp(self)
        runner = pipeline.TaskRunner("manual-offline", dict(
            city="Birmingham", state="AL", source="crexi", listing_urls=URLS[0],
            price_min=0, price_max=5000, workers=1, target=1))
        with patch.object(runner, "_source_detail", side_effect=RuntimeError(BUDGET)) as detail:
            runner.run()
        detail.assert_called_once()
        logs = "\n".join(event.get("message", "") for event in runner.history)
        self.assertIn("读取重试预算已用尽", logs)
        self.assertNotIn("Traceback", logs)
        self.assertEqual(store.list_records(), [])
        pipeline.smarty.verify_address.assert_not_called()
