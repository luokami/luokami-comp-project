"""Completed page checkpoints are retained and expire without forced rescans."""
from datetime import datetime, timedelta
from contextlib import closing
import unittest
from unittest.mock import patch

import tests
from server import pipeline, store
from tests import test_listing_pipeline as fixtures
from tests import test_source_outcomes as outcomes
from tests.test_denied_pipeline import _success


class SearchIncrementalTests(unittest.TestCase):
    setUp = fixtures.ListingPipelineTests.setUp

    def key(self, **kwargs):
        return store.page_key("Birmingham", "AL", 500, 2000, source="crexi", **kwargs)

    def test_fully_checked_recent_search_is_not_automatically_reset(self):
        key = self.key()
        store.page_mark(key, 1)
        store.page_mark(key, 2)
        store.page_limit_set(key, 2)
        runner = pipeline.TaskRunner("offline-incremental", dict(
            city="Birmingham", state="AL", source="crexi", workers=1,
            target=1, price_min=500, price_max=2000))
        with patch.object(pipeline.crexi, "SEQUENTIAL_PAGES", False, create=True), \
                patch.object(pipeline.crexi, "search_candidates") as search, \
                patch.object(store, "page_reset") as reset:
            runner.run()
        search.assert_not_called()
        reset.assert_not_called()
        self.assertEqual(store.page_seen_set(key), {1, 2})
        self.assertEqual(runner.approved, 0)
        self.assertTrue(any("保留翻页进度" in e.get("message", "") for e in runner.history))

    def test_expired_pages_become_eligible_without_erasing_the_checkpoint(self):
        key = self.key()
        store.page_mark(key, 1)
        store.page_mark(key, 2)
        with closing(store._con()) as db, db:
            db.execute("UPDATE searched_pages SET visited_at=? WHERE search_key=? AND page=1",
                       ((datetime.now() - timedelta(hours=25)).isoformat(), key))
        self.assertEqual(store.page_seen_set(key), {2})
        with closing(store._con()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM searched_pages WHERE search_key=?", (key,)).fetchone()[0], 2)

    def test_checkpoint_does_not_leak_across_budget_city_or_source(self):
        store.page_mark(self.key(), 1)
        for key in (store.page_key("Birmingham", "AL", 0, 5000, source="crexi"),
                    store.page_key("Los Angeles", "CA", 500, 2000, source="crexi"),
                    store.page_key("Birmingham", "AL", 500, 2000, source="cbre")):
            self.assertEqual(store.page_seen_set(key), set())

    def test_stale_page_total_does_not_cap_new_daily_results(self):
        key = self.key()
        store.page_limit_set(key, 2)
        with closing(store._con()) as db, db:
            db.execute("UPDATE page_limits SET checked_at=? WHERE search_key=?",
                       ((datetime.now() - timedelta(hours=25)).isoformat(), key))
        self.assertEqual(store.page_limit_get(key), 0)


class SearchGuardTests(unittest.TestCase):
    setUp = outcomes.SourceOutcomeTests.setUp
    run_sources = outcomes.SourceOutcomeTests.run_sources

    def test_complete_recent_sequential_source_is_skipped(self):
        key = store.page_key("Birmingham", "AL", 500, 2000, source="cbre")
        store.page_mark(key, 1)
        store.page_mark(key, 2)
        store.page_limit_set(key, 2)
        messages, calls = self.run_sources(cbre=[])
        self.assertEqual(calls["cbre"], [])
        self.assertTrue(any("近期已完整检查" in line for line in messages))

    def test_identical_id_set_stops_even_when_site_claims_more_pages(self):
        first = dict(_success("cbre", 123), total_pages=100, page_ok=True)
        messages, calls = self.run_sources(cbre=[first, dict(first), dict(first)])
        self.assertEqual(calls["cbre"], [1, 2, 3])
        self.assertTrue(any("重复同一批挂牌" in line for line in messages))
        key = store.page_key("Birmingham", "AL", 500, 2000, source="cbre")
        self.assertEqual(store.page_seen_set(key), {1, 2})

    def test_unconfirmed_page_stops_on_first_repeat(self):
        first = dict(_success("cbre", 123), total_pages=100, page_ok=None)
        messages, calls = self.run_sources(cbre=[first, dict(first)])
        self.assertEqual(calls["cbre"], [1, 2])
        self.assertTrue(any("重复同一批挂牌" in line for line in messages))

    def test_repeated_raw_ids_with_recovered_addresses_reach_next_page(self):
        pages = [dict(_success("cbre", n), page_ids=[123, 234], skipped_count=1, total_pages=0)
                 for n in (123, 234)]
        pages.append(dict(_success("cbre", 345), page_ids=[345], last_page=True))
        _, calls = self.run_sources(cbre=pages)
        self.assertEqual(calls["cbre"], [1, 2, 3])
        self.assertEqual({row["address"].split()[0] for row in store.list_records()}, {"123", "234", "345"})

    def test_cbre_partial_render_dispatches_without_checkpoint(self):
        partial = dict(_success("cbre", 123), status="warn", missing_cards=2, page_ids=[123], total_pages=0)
        last = dict(_success("cbre", 234), page_ids=[234], last_page=True)
        _, calls = self.run_sources(cbre=[partial, last])
        self.assertEqual(calls["cbre"], [1, 2])
        key = store.page_key("Birmingham", "AL", 500, 2000, source="cbre")
        self.assertNotIn(1, store.page_seen_set(key))
        self.assertEqual({row["address"].split()[0] for row in store.list_records()}, {"123", "234"})

    def test_explicit_nonoffice_is_filtered_before_detail_or_record(self):
        page = dict(_success("cbre", 123), total_pages=1, page_ok=True, last_page=True)
        page["candidates"][0]["use_type"] = "Retail"
        messages, _ = self.run_sources(cbre=[page])
        self.assertEqual(store.list_records(), [])
        pipeline.smarty.verify_address.assert_not_called()
        self.assertTrue(any("搜索前置剔除" in line for line in messages))


if __name__ == "__main__":
    unittest.main()
