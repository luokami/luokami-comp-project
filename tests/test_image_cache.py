"""在临时目录测试截图接口，避免访问本机房源图片和数据库。"""
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

import tests
import run
from server import config, image_cache


class ImageCacheTests(unittest.TestCase):
    def test_first_write_after_restart_trims_old_cache(self):
        self.cache.mkdir()
        old = self.cache / (("f" * 64) + ".jpg")
        old.write_bytes(b"old cache")
        Image.new("RGB", (80, 60), "blue").save(self.source)
        with patch.object(image_cache, "_writes", iter([1])), \
                patch.object(image_cache, "_CACHE_BYTES", 0):
            response = self.get("thumb")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(old.exists())

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.shots = self.root / "screenshots"
        self.shots.mkdir()
        self.cache = self.root / "image_cache"
        self.source = self.shots / "房源.png"
        self.enterContext(patch.object(run, "SHOTS", self.shots))
        self.enterContext(patch.object(config, "DATA_DIR", self.root))
        self.client = self.enterContext(TestClient(run.app))

    def get(self, variant=None, *, path=None, etag="", method="GET"):
        params = {"path": str(path or self.source)}
        if variant is not None:
            params["variant"] = variant
        return self.client.request(method, "/api/screenshot", params=params,
                                   headers={"If-None-Match": etag})

    def test_original_and_derivatives_reuse_cache(self):
        Image.effect_noise((1600, 1000), 50).save(self.source)
        original = self.source.read_bytes()
        response = self.get()
        self.assertEqual(response.content, original)
        self.assertEqual(self.get("original").content, original)
        self.assertFalse(self.cache.exists())
        tags = {response.headers["etag"]}
        for variant, size in [("thumb", (240, 150)), ("preview", (1280, 800))]:
            with self.subTest(variant=variant):
                first = self.get(variant)
                self.assertEqual(first.status_code, 200)
                self.assertLess(len(first.content), len(original))
                with Image.open(BytesIO(first.content)) as image:
                    self.assertEqual(image.size, size)
                tag = first.headers["etag"]
                self.assertNotIn(tag, tags)
                tags.add(tag)
                self.assertIn("must-revalidate", first.headers["cache-control"])
                self.assertIn("last-modified", first.headers)
                with patch.object(image_cache, "_render", side_effect=AssertionError("re-encoded")):
                    self.assertEqual(self.get(variant).content, first.content)
                    head = self.get(variant, method="HEAD")
                    self.assertEqual(head.content, b"")
                    self.assertEqual(int(head.headers["content-length"]), len(first.content))
                with patch.object(image_cache, "_cached", side_effect=AssertionError("read cache")):
                    result = self.get(variant, etag=f'"other", W/{tag}')
                    self.assertEqual((result.status_code, result.content), (304, b""))
                    self.assertEqual(result.headers["etag"], tag)
        self.assertEqual(self.source.read_bytes(), original)

    def test_small_image_update_and_deletion_invalidate_cache(self):
        Image.new("RGB", (50, 80), "red").save(self.source, "BMP")
        original = self.get()
        before = self.get("thumb")
        with Image.open(BytesIO(before.content)) as image:
            self.assertEqual(image.size, (50, 80))
        stat = self.source.stat()
        Image.new("RGB", (50, 80), "blue").save(self.source, "BMP")
        os.utime(self.source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
        self.assertEqual(self.source.stat().st_size, stat.st_size)
        self.assertEqual(self.get(etag=original.headers["etag"]).content, self.source.read_bytes())
        after = self.get("thumb", etag=before.headers["etag"])
        self.assertEqual(after.status_code, 200)
        self.assertNotEqual(after.headers["etag"], before.headers["etag"])
        self.assertNotEqual(after.content, before.content)
        self.source.unlink()
        self.assertEqual(self.get("thumb", etag=after.headers["etag"]).status_code, 404)

    def test_reject_outside_directory_and_corrupt_images(self):
        outside = self.root / "other.png"
        Image.new("RGB", (50, 80)).save(outside)
        for path in [self.shots, outside, self.shots / ".." / outside.name]:
            for variant in ("original", "thumb", "preview"):
                self.assertEqual(self.get(variant, path=path, etag="*").status_code, 404)
        self.source.write_bytes(b"not an image")
        self.assertEqual(self.get("thumb").status_code, 415)
        self.assertEqual(self.get("invalid").status_code, 422)
        self.assertEqual(self.get().content, self.source.read_bytes())

    def test_concurrent_requests_and_disk_limit(self):
        Image.new("RGBA", (256, 256), "#FF000080").save(self.source)

        def request(_):
            return image_cache.screenshot_response(str(self.source), self.shots, self.cache, "thumb").body

        with patch.object(image_cache, "_render", wraps=image_cache._render) as render:
            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(request, range(12)))
            self.assertEqual(render.call_count, 1)
            self.assertEqual(len(set(results)), 1)
        self.assertEqual(len(list(self.cache.iterdir())), 1)
        other = self.cache / "other.jpg"
        other.write_bytes(b"unrelated")
        with patch.object(image_cache, "_CACHE_BYTES", 0):
            image_cache._trim_cache(self.cache)
        self.assertEqual(list(self.cache.iterdir()), [other])
