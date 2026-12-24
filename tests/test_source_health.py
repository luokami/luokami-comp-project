from contextlib import closing
from datetime import datetime, timedelta
import time
import unittest
from unittest.mock import patch

from server import pipeline, store
from server.source_queue import SourceQueue
from server.source_recovery import SourceRecovery
from tests import test_listing_pipeline as fixtures
from tests.test_denied_pipeline import _result


class SourceHealthTests(unittest.TestCase):
    setUp = fixtures.ListingPipelineTests.setUp

    def checkpoint(self, city, source="officespace", age=1):
        key = store.page_key(city, "CA", 0, 5000, source=source)
        stamp = (datetime.now() - timedelta(hours=age)).isoformat(timespec="seconds")
        with closing(store._con()) as db, db:
            db.execute("INSERT INTO page_limits VALUES(?,1,?)", (key, stamp))
            db.execute("INSERT INTO searched_pages VALUES(?,1,?)", (key, stamp))
        return key

    def test_old_pages_remain_in_storage_but_only_officespace_is_due(self):
        key = self.checkpoint("Hayward", age=7)
        self.assertEqual(store.page_window(key), (set(), 0, None))
        self.assertEqual(store.page_seen_set(key, 24), {1})
        self.assertEqual(store.page_limit_get(key, 1), 1)
        self.assertEqual(store.page_limit_get(self.checkpoint("Hayward", "cityfeet", 7)), 1)

    def test_first_expiry_controls_recheck_and_partial_pages_never_skip(self):
        key = self.checkpoint("Hayward")
        with closing(store._con()) as db, db:
            db.execute("UPDATE page_limits SET total_pages=2 WHERE search_key=?", (key,))
        self.assertIsNone(store.page_window(key)[2])
        stamp = datetime.now() - timedelta(hours=4)
        with closing(store._con()) as db, db:
            db.execute("INSERT INTO searched_pages VALUES(?,2,?)", (key, stamp.isoformat()))
        self.assertEqual(store.page_window(key)[2], stamp + timedelta(hours=6))

    def test_skip_chain_does_not_spend_network_slots(self):
        cities = ["Hayward", "Escondido", "Torrance", "Orange", "Mobile", "Concord", "Pasadena"]
        for city in cities[:4]:
            self.checkpoint(city)
        runner = pipeline.TaskRunner("health", dict(scope="state", city="", state="CA",
            source="officespace,cbre", workers=2, target=2, price_min=0, price_max=5000))
        runner.city_index = 1
        runner._city_order = tuple(cities)
        runner._parked_details = []
        runner._prefetched = {("officespace", "Mobile"), ("officespace", "Concord")}
        runner._next_city = cities[1]
        runner._upcoming_cities = tuple(cities[1:4])
        runner._city_deadline = time.time() + 8
        import threading
        read = threading.Event()
        visited = []

        def office(city, *args, **kwargs):
            visited.append(city)
            read.set()
            yield _result("warn", "none", empty=True)

        def wait(*args, **kwargs):
            read.wait(3)
            return _result("warn", "none", empty=True)

        with patch.object(pipeline.feed_of("officespace")[0], "search_pages", side_effect=office), \
                patch.object(pipeline.cbre, "search_candidates", side_effect=wait):
            runner._run_city(cities[0], "CA", 2)
        self.assertEqual(visited, ["Pasadena"])
        row = runner.source_progress.snapshot()["rows"]["officespace"]
        self.assertIn("Hayward", row["skip_reason"])
        self.assertGreater(row["next_check_at"], time.time())
        runner.source_progress.begin_city("Orange", {"officespace":"OfficeSpace"})
        self.assertFalse(runner.source_progress.snapshot()["rows"]["officespace"]["next_check_at"])

    def test_manual_hold_is_routed_to_restricted_cleanup(self):
        policy = SourceRecovery()
        q = SourceQueue(policy, "loopnet")
        card = dict(listing_url="local/1")
        q.defer(card, read_after=time.monotonic() + 300)
        policy.hold_manual("loopnet")
        self.assertEqual(q.cooldown_status(), [])
        self.assertIs(q.get(False), card)
        self.assertTrue(policy.failure("loopnet")["requires_verification"])

    def test_ordinary_403_is_not_a_verification_prompt(self):
        progress = pipeline.SourceProgress()
        progress.begin_city("Hayward", {"loopnet": "LoopNet"})
        progress.detail_result("loopnet", {"http_status":403, "blocked":True})
        self.assertNotIn("manual_phase", progress.snapshot()["rows"]["loopnet"])
        progress.detail_result("loopnet", {"requires_verification":True, "blocked":True})
        progress.begin_city("Orange", {"loopnet":"LoopNet"})
        progress.note_verification("loopnet", "列表", {"requires_verification":True})
        self.assertEqual(progress.snapshot()["rows"]["loopnet"]["manual_phase"], "详情")
