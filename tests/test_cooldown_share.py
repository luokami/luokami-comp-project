"""用真实队列和临时库复现六名工人只有冷却候选的情况。"""
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import tests
from server import pipeline, source_queue, store
from tests import test_listing_pipeline as fixtures
from tests.test_denied_pipeline import _result


class CooldownShareTests(unittest.TestCase):
    setUp = fixtures.ListingPipelineTests.setUp

    @staticmethod
    def page_set(city):
        return store.page_seen_set(store.page_key(city, "AL", 500, 2000, source="cbre"))

    def run_case(self, *, third_city=False, cancel=False, peer="cbre", dry_current=False, ambiguous=False):
        runner = pipeline.TaskRunner("offline-cooling", dict(
            city="", scope="state", state="AL", cities=["Birmingham", "Mobile", "Huntsville"],
            source=f"loopnet,{peer}", workers=6, price_min=500, price_max=2000, target=10))
        runner._next_city = "Mobile"
        runner._upcoming_cities = ("Mobile", "Huntsville")
        runner._city_deadline = time.time() + 20
        parked, expired = threading.Event(), threading.Event()
        clock = SimpleNamespace(monotonic=lambda: time.monotonic() + (301 if expired.is_set() else 0))
        pages, reads = [], []
        target = "Huntsville" if third_city else "Mobile"
        zip_code = "35801" if third_city else "36602"

        class ObservedQueue(pipeline.SourceQueue):
            def defer(self, candidate, *, read_after=0):
                super().defer(candidate, read_after=read_after)
                if read_after:
                    parked.set()

        def loopnet(city, *args, **kwargs):
            if city != "Birmingham":
                return _result("warn", "end", empty=True)
            return _result("pass", "current", page_ok=True, total_pages=1,
                           candidates=[dict(address="114 Example St, Birmingham, AL 35203",
                                            listing_url="https://www.loopnet.com/Listing/example/114/")])

        def peer_listing(city, *args, page, **kwargs):
            if city == "Birmingham":
                parked.wait(2)
                if dry_current:
                    pages.append((city, page))
                    return _result("pass", "filtered", filtered=True, page_ok=True,
                                   page_ids=[f"b{page}"], total_pages=12, last_page=page==12)
                return _result("warn", "end", empty=True)
            pages.append((city, page))
            if ambiguous and city == "Mobile" and page == 1:
                return _result("pass", "unknown city", page_ok=True, page_ids=["m1"],
                               candidates=[dict(address="110 Example St")], total_pages=2)
            if city == "Mobile" and (third_city or page == 1):
                if cancel and page == 2:
                    runner.stopped = True
                return _result("pass", "filtered", page_ok=True, page_ids=[f"m{page}"],
                               filtered=True, skipped_count=int(page == 1),
                               last_page=page == 5, total_pages=5)
            if city == target and page == (1 if third_city else 2):
                card = dict(
                    address=f"812 Example St, {target}, AL {zip_code}",
                    listing_url=f"https://www.{peer}.com/listing/812")
                return _result("pass", "ahead", candidates=[card], page_ok=True, last_page=True, total_pages=page)
            return _result("warn", "end", empty=True)

        def detail(source, url, **kwargs):
            reads.append((source, expired.is_set()))
            if source == "loopnet" and not parked.is_set():
                return dict(cooldown_pending=True, read_after=clock.monotonic() + 300)
            if source == peer:
                expired.set()  # 仅推进队列时钟，核对原候选会在冷却后再次领取。
            return {"gone": True}

        timer = threading.Timer(7, lambda: setattr(runner, "stopped", True))
        timer.start()
        try:
            with patch.object(pipeline, "SourceQueue", ObservedQueue), \
                    patch.object(source_queue, "time", clock), \
                    patch.object(pipeline.loopnet, "search_candidates", side_effect=loopnet), \
                    patch.object(pipeline.feed_of(peer)[0], "search_candidates", side_effect=peer_listing), \
                    patch.object(runner, "_source_detail", side_effect=detail):
                runner._run_city("Birmingham", "AL", 10)
        finally:
            timer.cancel()
            timer.join()

        logs = [e.get("message") for e in runner.history]
        self.assertTrue(parked.is_set(), logs)
        self.assertEqual(runner.stopped, cancel, logs)
        if cancel:
            self.assertEqual(reads, [("loopnet", False)], logs)
            self.assertEqual(store.list_records(), [])
        else:
            self.assertEqual(reads, [("loopnet", False), (peer, False), ("loopnet", True)], logs)
            rows = store.list_records()
            self.assertCountEqual([r["quality"]["retry_context"]["search_scope"]["city"] for r in rows],
                                  ["Birmingham", target], logs)
        return pages

    def test_next_page_before_cooldown_expires(self):
        pages = self.run_case()
        self.assertEqual(pages[:2], [("Mobile", 1), ("Mobile", 2)])
        self.assertEqual(self.page_set("Mobile"), {2})

    def test_large_schedule_has_bounded_lookahead_and_preserves_order(self):
        cities = [f"City {i}" for i in range(273)]
        runner = pipeline.TaskRunner("offline-window", dict(
            scope="state", cities=cities, state="AL", source="cbre", workers=6, target=10))
        visited = []

        def inspect_window(city, state, remaining):
            visited.append((city, runner._upcoming_cities))
            return 0

        with patch.object(runner, "_run_city", side_effect=inspect_window), \
                patch.object(pipeline.browser, "close_current"):
            runner._run_state()
        self.assertEqual(visited, [(city, tuple(cities[i+1:i+4])) for i, city in enumerate(cities)])

    def test_cooling_and_three_dry_current_pages_release_other_source(self):
        pages = self.run_case(dry_current=True)
        self.assertEqual(pages[:5], [("Birmingham", 1), ("Birmingham", 2), ("Birmingham", 3),
                                    ("Mobile", 1), ("Mobile", 2)])
        self.assertEqual(self.page_set("Birmingham"), {1, 2, 3})

    def test_ambiguous_address_does_not_block_next_page_while_cooling(self):
        pages = self.run_case(ambiguous=True)
        self.assertEqual(pages[:2], [("Mobile", 1), ("Mobile", 2)])
        self.assertEqual(self.page_set("Mobile"), {2})

    def test_nonsequential_prefetch_skips_checked_page_without_cached_total(self):
        key = store.page_key("Mobile", "AL", 500, 2000, source="crexi")
        store.mark_completed_pages({(key, 1)})
        self.assertFalse(store.page_limit_get(key))
        pages = self.run_case(peer="crexi")
        self.assertEqual([page for city, page in pages if city == "Mobile"], [2])
        self.assertEqual(store.page_seen_set(key), {1, 2})

    def test_move_to_third_city_after_three_dry_pages(self):
        pages = self.run_case(third_city=True)
        self.assertEqual(pages, [("Mobile", 1), ("Mobile", 2), ("Mobile", 3), ("Huntsville", 1)])
        self.assertEqual(self.page_set("Mobile"), {2, 3})
        self.assertEqual(self.page_set("Huntsville"), {1})

    def test_cancel_does_not_commit_parked_or_partial_page(self):
        pages = self.run_case(third_city=True, cancel=True)
        self.assertEqual(pages, [("Mobile", 1), ("Mobile", 2)])
        self.assertFalse(self.page_set("Mobile"))
        self.assertFalse(store.page_seen_set(store.page_key("Birmingham", "AL", 500, 2000, source="loopnet")))
