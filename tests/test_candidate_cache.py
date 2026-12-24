from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from server.candidate_cache import CandidateCache


class CandidateCacheTests(unittest.TestCase):
    key = "cbre|office-v1|mesa|az|0-5000"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = 10000
        self.cache = CandidateCache(self.root, clock=lambda: self.now)
        self.card = dict(address="123 Main St, Mesa, AZ", price_uncertain=True,
                         listing_url="https://www.cbre.com/properties/details/US-SMPL-1/mesa")
        self.page = dict(status="pass", screenshot="task12_cbre.png", candidates=[self.card])

    def test_images_order_persistence_and_discard(self):
        for name in ("_screen_card", "_listing_card_photo", "_loopnet_card"):
            self.card[name] = dict(url=self.card["listing_url"], image=b"\xff\xd8\xff\xde\xfe")
        self.page["candidates"].append(dict(address="124 Main St, Mesa, AZ"))
        self.assertTrue(self.cache.put(self.key, 2, self.page))
        self.assertIsInstance(self.card["_screen_card"]["image"], bytes)
        other = CandidateCache(self.root, clock=lambda: self.now)
        replay = other.get(self.key, 2)
        self.assertEqual(replay, self.page)
        replay["candidates"].pop()
        self.assertEqual(self.cache.get(self.key, 2), self.page)
        self.assertIsNone(other.get(self.key, 1))
        self.assertIsNone(other.get(self.key.replace("5000", "4000"), 2))
        other.discard(self.key, 2)
        self.assertIsNone(self.cache.get(self.key, 2))

    def test_expiry(self):
        office = "officespace|mesa|az|0-5000"
        for key in (office, self.key):
            self.assertTrue(self.cache.put(key, 1, self.page))
        self.now += 21600
        self.assertIsNone(self.cache.get(office, 1))
        self.assertEqual(self.cache.get(self.key, 1), self.page)
        self.now += 64800
        self.assertIsNone(self.cache.get(self.key, 1))

    def test_incomplete_and_denied_pages(self):
        partial = dict(self.page, status="warn", missing_cards=2, last_page=False)
        self.assertTrue(self.cache.put(self.key, 1, partial))
        self.assertEqual(self.cache.get(self.key, 1), partial)
        self.assertFalse(self.cache.put("cityfeet|mesa|az|0-5000", 1, partial))
        for flags in (dict(http_status=403), dict(cancelled=True), dict(blocked=True),
                      dict(skipped_count=1), dict(page_ok=False), dict(requires_verification=True),
                      dict(retryable=True), dict(candidates=[]), dict(auth_required=True)):
            for page in (self.page, partial):
                self.assertFalse(self.cache.put(self.key, 2, dict(page, **flags)))
        self.assertIsNone(self.cache.get(self.key, 2))

    def test_unsafe_inputs(self):
        for unsafe in (dict(headers={"Cookie": "example"}), dict(raw_price="Bearer example"),
                       dict(listing_url=self.card["listing_url"] + "?%74oken=hidden"),
                       dict(_listing_card_photo=dict(url="https://example.com/", image=b"abc")),
                       dict(unknown=b"hello"), dict(browser=object()), dict(price=float("nan"))):
            page = dict(self.page, candidates=[dict(self.card, **unsafe)])
            self.assertFalse(self.cache.put(self.key, 1, page))
        self.assertFalse(self.cache.path.exists())

    def test_size_and_replacement(self):
        cache = CandidateCache(self.root, max_bytes=300, clock=lambda: self.now)
        for number in (1, 2, 2):
            self.assertTrue(cache.put(self.key, number, self.page))
        self.assertIsNone(cache.get(self.key, 1))
        self.assertFalse(cache.put(self.key, 2, dict(self.page, message="x" * 500)))
        self.assertEqual(cache.get(self.key, 2), self.page)

    def test_concurrent_and_corrupt(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda n: self.cache.put(self.key, n, self.page), range(1, 19)))
        self.assertTrue(all(results))
        for n in range(1, 19):
            self.assertEqual(self.cache.get(self.key, n), self.page)
        with closing(sqlite3.connect(self.cache.path)) as db, db:
            db.execute("UPDATE pages SET payload=?", (b"not JSON",))
        self.assertIsNone(self.cache.get(self.key, 2))
        self.cache.path.write_bytes(b"damaged database")
        self.assertFalse(self.cache.put(self.key, 1, self.page))
        self.assertIsNone(self.cache.get(self.key, 1))
        self.cache.discard(self.key, 1)
