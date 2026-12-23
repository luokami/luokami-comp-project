"""临时图片缓存容量、淘汰及旧库兼容。不访问线上或在跑任务。"""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from server import config, loaded_photos as cache


URL = "https://www.cbre.com/properties/details/TEST-1/main"
SRC = "https://example.com/photo-"


class PhotoCapacityTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=self.root,
                                         DB_PATH=self.root / "app.db", SHOTS_DIR=self.root))
        self.now = self.enterContext(patch.object(cache.time, "time", return_value=1000))

    def save(self, name, n=8000, ttl=3600, rendered=False):
        body = b"GIF89a" + bytes(n - 6)
        self.assertTrue(cache.put(URL, SRC + name, body, {"cache-control": f"max-age={ttl}"},
                                  rendered=rendered))
        return body

    def test_existing_database_keeps_more_than_1024_images(self):
        self.assertEqual(cache._MAX_CACHE_BYTES, 5 * 1024 ** 3)
        with closing(sqlite3.connect(cache._path())) as db, db:
            db.execute("""CREATE TABLE images (key BLOB PRIMARY KEY, stored REAL, expires REAL,
                          digest BLOB, body BLOB)""")
            db.executemany("INSERT INTO images VALUES (?, 1000, 2000, NULL, zeroblob(8000))",
                           [(cache._key(URL, SRC + str(i)),) for i in range(1024)])
        latest = self.save("latest")
        self.assertEqual(cache.get(URL, SRC + "latest"), latest)
        with closing(sqlite3.connect(cache._path())) as db:
            self.assertEqual(db.execute("SELECT count(*), min(rowid) FROM images").fetchone(), (1025, 1))
            statements = []
            db.set_trace_callback(statements.append)
            cache._trim(db)
            self.assertFalse(any("FROM images" in sql for sql in statements))

    def test_byte_limit_covers_rendered_and_original_and_preserves_archives(self):
        archive = self.root / "r1_photo0.jpg"
        archive.write_bytes(b"archive")
        with patch.object(cache, "_MAX_CACHE_BYTES", 30000):
            self.save("a")
            self.save("b", rendered=True)
            last = self.save("c")
            large = self.save("d", 22000, rendered=True)
            self.assertIsNone(cache.get(URL, SRC + "a"))
            self.assertIsNone(cache.get_rendered(URL, SRC + "b"))
            self.assertEqual(cache.get(URL, SRC + "c"), last)
            self.assertEqual(cache.get_rendered(URL, SRC + "d"), large)
        self.assertEqual(archive.read_bytes(), b"archive")

    def test_expired_first_and_replacement_charged_once(self):
        with patch.object(cache, "_MAX_CACHE_BYTES", 16000):
            oldest = self.save("a")
            self.save("b", ttl=2)
            self.now.return_value += 3
            self.save("c")
            self.save("c", rendered=True)
            self.assertEqual(cache.get(URL, SRC + "a"), oldest)
            self.assertIsNone(cache.get(URL, SRC + "b"))
            self.assertIsNone(cache.get(URL, SRC + "c"))
            self.assertIsNotNone(cache.get_rendered(URL, SRC + "c"))

    def test_single_image_and_expiry_limits_unchanged(self):
        body = self.save("a", 2 * 1024 * 1024, ttl=86400)
        self.assertFalse(cache.put(URL, SRC + "b", body + b"x", {}))
        self.now.return_value += 6 * 3600
        self.assertIsNone(cache.get(URL, SRC + "a"))
