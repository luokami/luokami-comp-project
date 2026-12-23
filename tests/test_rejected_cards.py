"""非办公卡片历史仅使用临时库、合成挂牌和可控时间。"""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

import tests
from server.source_sync import REJECTION_TTL, SourceSync, card_revision


def card(n=21):
    url = f"https://www.cityfeet.com/cont/listing/main/{n}"
    return dict(listing_url=url, address=f"{n} Main St", price="$1200/MO",
                _screen_card=dict(url=url, text="Retail For Lease", image=b"fake-image"))


class RejectionTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "source_sync.sqlite3"
        self.now = 100
        self.cache = SourceSync(self.path, clock=lambda: self.now, max_entries=2)
        self.first = card()
        self.cache.track("cityfeet", [self.first])
        self.first["source"] = "cityfeet"
        self.assertTrue(self.cache.remember_rejection("cityfeet", self.first))

    def test_persistent_fixed_ttl_and_only_hashes_on_disk(self):
        self.assertEqual(REJECTION_TTL, 7 * 86400)
        self.now -= 1
        self.assertFalse(self.cache.was_rejected("cityfeet", self.first))
        self.now += REJECTION_TTL
        other = SourceSync(self.path, clock=lambda: self.now)
        current = card()
        other.track("cityfeet", [current])
        self.assertTrue(other.was_rejected("cityfeet", current))
        self.assertTrue(other.remember_rejection("cityfeet", current))
        self.now += 1
        self.assertFalse(other.was_rejected("cityfeet", current))
        for token in (b"Main St", b"cityfeet", b"Retail", b"fake-image", b"$1200"):
            self.assertNotIn(token, self.path.read_bytes())

    def test_changed_picture_invalidates_only_rejection(self):
        for image in (b"different", b"", None):
            self.first["_screen_card"]["image"] = image
            self.assertEqual(card_revision(self.first), self.first["_revision"])
            self.assertFalse(self.cache.was_rejected("cityfeet", self.first))

    def test_changes_invalidate_stale_results_and_reversion(self):
        changed = card()
        changed["_screen_card"]["text"] = "Office For Lease"
        self.cache.track("cityfeet", [changed])
        self.assertFalse(self.cache.was_rejected("cityfeet", changed))
        self.assertFalse(self.cache.was_rejected("cityfeet", self.first))
        self.assertFalse(self.cache.remember_rejection("cityfeet", self.first))
        self.cache.track("cityfeet", [self.first])
        self.assertFalse(self.cache.was_rejected("cityfeet", self.first))

    def test_missing_stale_mismatched_private_or_unregistered_cards(self):
        unknown = card(22)
        unknown["_revision"] = card_revision(unknown)
        for item in [card(), unknown, dict(self.first, source="cbre"), dict(self.first, price="$900/MO"),
                     dict(self.first, listing_url=self.first["listing_url"] + "?token=secret"),
                     dict(self.first, listing_url="https://www.cbre.com/test")]:
            self.assertFalse(self.cache.was_rejected("cityfeet", item))
            self.assertFalse(self.cache.remember_rejection("cityfeet", item))
        self.assertFalse(self.cache.was_rejected("cbre", self.first))
        unsafe = card()
        unsafe["listing_url"] += "?%74oken=secret"
        self.cache.track("cityfeet", [unsafe])
        self.assertFalse(self.cache.remember_rejection("cityfeet", unsafe))

    def test_capacity_and_detail_cache_independence(self):
        detail = dict(address=self.first["address"], price="$1200/MO")
        self.cache.save("cityfeet", self.first["listing_url"], detail)
        for n in [22, 23]:
            item = card(n)
            self.cache.track("cityfeet", [item])
            self.assertTrue(self.cache.remember_rejection("cityfeet", item))
        self.assertFalse(self.cache.was_rejected("cityfeet", self.first))
        self.assertTrue(self.cache.was_rejected("cityfeet", item))
        self.assertEqual(self.cache.get("cityfeet", self.first["listing_url"]), detail)

    def test_bad_cache_falls_back(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE rejected_cards SET digest='broken'")
        self.assertFalse(self.cache.was_rejected("cityfeet", self.first))
        self.path.write_bytes(b"broken")
        self.assertFalse(self.cache.was_rejected("cityfeet", self.first))
        self.assertFalse(self.cache.remember_rejection("cityfeet", self.first))
