"""挂牌版本、图片初筛和真实调度链的离线回归。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import tests
from server import config, pipeline, store
from server.shared_pacing import SharedPacing
from server.source_reads import SourceReads, detail_key
from server.source_recovery import SourceRecovery
from server.source_sync import CARD_DETAIL_TTL, SourceSync, card_revision
from tests import test_listing_pipeline as fixtures
from tests.test_card_screen import card, answer
from tests.test_parallel_dispatch import _page


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "source_sync.sqlite3"
        self.now = 1000
        self.sync = SourceSync(self.path, clock=lambda: self.now)
        self.card = card(price="$1500/MO", area="1234")
        self.url = self.card["listing_url"]
        self.detail = dict(address=self.card["address"], price="$1500/MO", photo_urls=["https://cdn.example/a.jpg"])

    def test_unchanged_can_reuse_without_extending_expiry(self):
        self.assertEqual(self.sync.track("cityfeet", [self.card])["new"], 1)
        rev = self.card["_revision"]
        self.sync.save("cityfeet", self.url, self.detail, rev)
        self.now += CARD_DETAIL_TTL - 1
        sync = SourceSync(self.path, clock=lambda: self.now)
        self.assertEqual(sync.track("cityfeet", [self.card])["unchanged"], 1)
        self.assertTrue(sync.has_recent("cityfeet", self.card))
        self.assertEqual(sync.get("cityfeet", self.url, rev), self.detail)
        self.assertIsNone(sync.get("cityfeet", self.url))
        self.now += 1
        self.assertIsNone(sync.get("cityfeet", self.url, rev))
        self.assertFalse(sync.has_recent("cityfeet", self.card))

    def test_changed_terms_or_suite_invalidate_even_short_cache(self):
        self.sync.track("cityfeet", [self.card])
        first = self.card["_revision"]
        for fields in [dict(price="$1250/MO"), dict(area="350"), dict(spaces=[{"name":"Suite 104"}]),
                       dict(use_type="Office"), dict(available_date="2027")]:
            self.assertNotEqual(card_revision(dict(self.card, **fields)), first)
        self.sync.save("cityfeet", self.url, self.detail, first)
        self.card["price"] = "$1250/MO"
        self.assertEqual(self.sync.track("cityfeet", [self.card])["changed"], 1)
        self.assertIsNone(self.sync.get("cityfeet", self.url, first))
        self.assertIsNone(self.sync.get("cityfeet", self.url, self.card["_revision"]))
        self.assertIsNone(self.sync.get("cityfeet", self.url))

    def test_changed_and_reverted_drops_old_memory_entries(self):
        reads = SourceReads(SharedPacing(False), persistent_cache=self.sync)
        def observe(price):
            self.card["price"] = price
            self.sync.track("cityfeet", [self.card])
            reads.observe_cards("cityfeet", [self.card])
        observe("A")
        keys = [("cityfeet", detail_key(self.url, r)) for r in (None, self.card["_revision"])]
        for key in keys:
            reads._save(key, self.detail)
            self.assertEqual(reads._get(key), self.detail)
        observe("B")
        observe("A")
        for key in keys:
            self.assertIsNone(reads._get(key))

    def test_no_screen_or_contact_text_on_disk_and_no_private_links(self):
        private = card(22)
        private["listing_url"] += "?token=private"
        self.assertEqual(self.sync.track("cityfeet", [private, self.card])["new"], 1)
        raw = self.path.read_bytes()
        for token in (b"Main St", b"Retail For Lease", b"cityfeet.com", b"private", b"JFIF"):
            self.assertNotIn(token, raw)
        self.path.write_bytes(b"broken")
        self.assertIsNone(self.sync.track("cityfeet", [self.card]))
        self.assertFalse(self.sync.has_recent("cityfeet", self.card))

    def test_real_scheduler_across_tasks_and_changed_card(self):
        fetch = Mock(return_value=self.detail)
        def read():
            cache = SourceSync(self.path, clock=lambda: self.now)
            cache.track("cityfeet", [self.card])
            reads = SourceReads(SharedPacing(False), persistent_cache=cache)
            key = detail_key(self.url, self.card["_revision"])
            with self.assertRaises(StopIteration) as done:
                next(SourceRecovery(scheduler=reads).scheduled("cityfeet", fetch, lambda: False, cache_key=key))
            return done.exception.value
        self.assertEqual(read(), self.detail)
        self.now += 600
        self.assertEqual(read(), self.detail)
        fetch.assert_called_once()
        self.card["area"] = "550"
        read()
        self.assertEqual(fetch.call_count, 2)


class ScreenPipelineTests(unittest.TestCase):
    setUp = fixtures.ListingPipelineTests.setUp

    def run_page(self, value, *, cached=False):
        data = _page("cityfeet", 101, 102)
        first = data["candidates"][0]
        snap = card(101)["_screen_card"]
        snap.update(url=first["listing_url"], text="101 Example St\nBirmingham, AL 35203\nRetail For Lease")
        first["_screen_card"] = snap
        runner = pipeline.TaskRunner("offline", dict(city="Birmingham", state="AL", workers=2,
            target=5, source="cityfeet", price_min=500, price_max=2000))
        if cached:
            runner._sync_cache.save("cityfeet", first["listing_url"],
                                     dict(address=first["address"], price="$2500/MO"), card_revision(first))
        with (patch.multiple(config, DEEPSEEK_API_KEY="test", DEEPSEEK_VISION_MODEL="deepseek-v4.1-flash",
                             DEEPSEEK_BASE_URL="https://test.invalid"),
              patch.object(pipeline.cityfeet, "search_candidates", return_value=data),
              patch.object(pipeline.cityfeet, "fetch_broker_info", return_value={"gone":True}) as fetch,
              patch.object(pipeline.card_screen.deepseek_client, "_chat_content", side_effect=value) as chat):
            runner.run()
        self.assertNotIn("_screen_card", first)
        logs = str(runner.history)
        self.assertNotIn("Traceback", logs)
        self.assertNotIn("base64", logs)
        self.assertNotIn("候选处理异常", logs)
        return chat.call_count, fetch.call_count, len(store.list_records())

    def test_exclude_only_verified_card_before_detail(self):
        raw = json.dumps({"cards":[answer(street="101 Example St")]})
        self.assertEqual(self.run_page([raw]), (1, 1, 1))

    def test_model_failure_keeps_both_cards(self):
        self.assertEqual(self.run_page(RuntimeError("offline")), (1, 2, 2))

    def test_recent_cache_does_not_trigger_paid_screen(self):
        self.assertEqual(self.run_page(RuntimeError("offline"), cached=True)[0], 0)
