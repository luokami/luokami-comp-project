"""Offline access failures must not consume LoopNet or CityFeet search pages."""
import queue
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import tests
from tests import test_backup_pipeline as backup
from tests import test_listing_pipeline as fixtures
from server import pipeline, store


def _result(status, message, **extra):
    return {"status": status, "message": message, "candidates": [],
            "screenshot": "", "total_pages": 0, **extra}


def _success(source, number):
    return _result("pass", "offline", page_ok=True, total_pages=2, candidates=[{
        "listing_url": f"https://www.{source}.com/listing/{number}",
        "address": f"{number} Example St, Birmingham, AL 35203",
        "agent": "Avery Reed", "phone": "205-555-0189", "email": "avery@example.org",
        "price": "$1,250/MO", "area": "800", "spaces": [fixtures.suite(101, 800, 1250)],
    }])


class DeniedPipelineTests(unittest.TestCase):
    def setUp(self):
        fixtures.ListingPipelineTests.setUp(self)
        self.enterContext(patch.object(pipeline, "queue", SimpleNamespace(
            Queue=backup._OfflineQueue, Empty=queue.Empty, Full=queue.Full,
        )))

    def run_sources(self, results):
        searches = {}
        for source, pages in results.items():
            feed, _, _ = pipeline.feed_of(source)
            self.enterContext(patch.object(feed, "fetch_broker_info", return_value={}))
            searches[source] = self.enterContext(patch.object(
                feed, "search_candidates",
                # Bound retries on older implementations that keep advancing after a failure.
                side_effect=[*pages, _result("fail", "拦截")],
            ))
        runner = pipeline.TaskRunner("offline-denied", {
            "city": "Birmingham", "state": "AL", "price_min": 500, "price_max": 2000,
            "source": ",".join(results), "workers": 1, "target": 5,
        })
        runner.run()
        logs = "\n".join(event.get("message", "") for event in runner.history)
        self.assertNotIn("Traceback", logs)
        self.assertCountEqual([r["source"] for r in store.list_records()],
                              [s for s, pages in results.items() if pages[0]["status"] == "pass"], logs)
        for source, pages in results.items():
            with self.subTest(source=source):
                key = store.page_key("Birmingham", "AL", 500, 2000, source=source)
                good_first = pages[0]["status"] == "pass"
                self.assertEqual(store.page_seen_set(key), {1} if good_first else set())
                self.assertEqual(store.page_limit_get(key), 2 if good_first else 0)
                self.assertEqual([c.kwargs["page"] for c in searches[source].call_args_list],
                                 list(range(1, len(pages) + 1)))

    def check_first_page(self, response):
        self.run_sources({
            "loopnet": [response], "cityfeet": [response],
            "crexi": [_success("crexi", 123), _result("fail", "拦截")],
        })

    def test_failure_without_chinese_keyword_leaves_other_source_running(self):
        self.check_first_page(_result("fail", "HTTP 403 Access Denied", blocked=True))

    def test_navigation_failure_does_not_mark_page(self):
        self.check_first_page(_result("fail", "Navigation timeout"))

    def test_empty_unconfirmed_page_does_not_mark_page(self):
        self.check_first_page(_result("warn", "No readable cards"))

    def test_first_page_not_found_is_local_to_the_source(self):
        self.check_first_page(_result("warn", "HTTP 404", not_found=True))

    def test_second_page_denial_preserves_first_page_and_page_count(self):
        self.run_sources({
            "loopnet": [_success("loopnet", 123), _result("fail", "HTTP 403")],
            "cityfeet": [_success("cityfeet", 456), _result("fail", "HTTP 429")],
        })
