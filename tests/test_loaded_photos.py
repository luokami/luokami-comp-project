"""独立临时缓存，模拟已完成的挂牌图片响应，不启动浏览器。"""
import io
from pathlib import Path
import random
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image
import tests
from server import browser, config, loaded_photos as cache
from server.steps import streetview as sv


URL = "https://www.cityfeet.com/cont/listing/office/123"
SRC = "https://cdn.example/photo.jpg?size=large"


class LoadedPhotos(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=self.root, DB_PATH=self.root / "app.db",
                                         SHOTS_DIR=self.root))
        self.enterContext(patch.object(sv, "_HASH_DB", self.root / "hashes.json"))
        self.enterContext(patch.object(sv, "stop_requested", return_value=False))
        self.event = self.enterContext(patch.object(sv.request_log, "record_event"))
        self.page = Mock(url=URL)
        self.new = self.enterContext(patch.object(sv, "new_page", return_value=self.page))
        self.get = self.page.context.request.get
        self.body = self.jpeg(42)
        self.headers = {"content-length": str(len(self.body)), "content-type": "image/jpeg"}
        self.info = dict(address="101 Main St", photo_urls=[SRC])

    @staticmethod
    def jpeg(seed):
        image = Image.frombytes("L", (350, 200), random.Random(seed).randbytes(350 * 200))
        out = io.BytesIO()
        image.save(out, format="JPEG")
        return out.getvalue()

    def simulate(self, *, url=URL, info=None, src=SRC):
        self.page.url = url
        with cache.collect(URL) as collector:
            cache.watch(self.page)
            event, callback = self.page.on.call_args.args
            self.assertEqual(event, "requestfinished")
            response = SimpleNamespace(url=src, status=200, headers=self.headers, body=lambda: self.body)
            callback(SimpleNamespace(frame=self.page.main_frame, resource_type="image",
                                     url=src, response=lambda: response))
            browser.safe_close(self.page)
            collector.save(self.info if info is None else info)

    def test_detail_body_reused_before_network_and_revalidated(self):
        self.simulate()
        self.assertEqual(cache.get(URL, SRC), self.body)
        self.page.remove_listener.assert_called_once()
        first, = sv.download_photo_urls([SRC], "r1", URL)
        second, = sv.download_photo_urls([SRC], "r2", URL)
        self.assertNotEqual(first, second)
        self.assertEqual(Path(first).read_bytes(), self.body)
        self.new.assert_not_called()
        self.get.assert_not_called()
        events = [call.kwargs for call in self.event.call_args_list]
        self.assertEqual([e["request_count"] for e in events if e["stage"] == "photo_summary"], [0, 0])
        self.assertEqual(sum(e.get("cache_hit", False) for e in events), 2)
        self.assertNotIn(b"cdn.example", cache._path().read_bytes())
        with patch.object(sv, "_is_shared_photo", return_value=True):
            self.get.return_value.status = 404
            with patch("server.steps.listing_photo_capture.capture_listing_photos", return_value=[]):
                self.assertEqual(sv.download_photo_urls([SRC], "r3", URL), [])

    def test_different_gallery_or_restricted_result_never_stored(self):
        for issue in ("blocked", "shared_gallery", "is_campus", "unverified_address", "gone"):
            self.simulate(info={**self.info, issue: True})
        self.simulate(url=URL + "/other")
        self.simulate(info=dict(self.info, photo_urls=[SRC + "&x=1"]))
        self.simulate(info=dict(self.info, http_status=403))
        self.assertFalse(cache._path().exists())

    def test_same_listing_www_redirect_keeps_already_loaded_original(self):
        self.simulate(url=URL.replace("www.cityfeet.com", "cityfeet.com"))
        self.assertEqual(cache.get(URL, SRC), self.body)

    def test_cbre_office_canonical_redirect_keeps_only_the_same_listing(self):
        original = ("https://www.cbre.com/properties/properties-for-lease/"
                    "commercial-space/details/US-SMPL-54439/ridgeview")
        canonical = original.replace("/commercial-space/", "/office/")
        with cache.collect(original) as collector:
            self.page.url = canonical
            cache.watch(self.page)
            _, callback = self.page.on.call_args.args
            response = SimpleNamespace(url=SRC, status=200, headers=self.headers, body=lambda: self.body)
            callback(SimpleNamespace(frame=self.page.main_frame, resource_type="image",
                                     url=SRC, response=lambda: response))
            browser.safe_close(self.page)
            collector.save(self.info)
        self.assertEqual(cache.get(original, SRC), self.body)
        for other in (canonical.replace("54439", "99999"),
                      canonical.replace("for-lease", "for-sale"),
                      canonical.replace("/ridgeview", "/other"),
                      canonical + "?suite=206", canonical + "#suite206",
                      canonical.replace("cbre.com", "cbre.com.evil.test")):
            with self.subTest(other=other):
                self.assertFalse(cache._same_gallery(other, original))

    def test_http_cache_headers_and_expiration(self):
        for value in ("private", "no-store", "max-age=0", "no-cache"):
            cache.put(URL, SRC, self.body, {"Cache-Control": value})
        self.assertFalse(cache._path().exists())
        with patch.object(cache.time, "time", return_value=1000) as now:
            cache.put(URL, SRC, self.body, {"Cache-Control": "max-age=10", "age": "1"})
            now.return_value += 8
            self.assertEqual(cache.get(URL, SRC), self.body)
            now.return_value += 1
            self.assertIsNone(cache.get(URL, SRC))

    def test_no_secrets_or_cross_listing_reuse(self):
        cache.put(URL + "?token=abc", SRC, self.body, {})
        cache.put(URL, SRC + "&signature=secret", self.body, {})
        self.assertFalse(cache._path().exists())
        cache.put(URL, SRC, self.body, {})
        self.assertIsNone(cache.get(URL + "4", SRC))
        self.assertIsNone(cache.get(URL, SRC + "&thumb=1"))
        with sqlite3.connect(cache._path()) as db:
            db.execute("UPDATE images SET digest='bad'")
        db.close()
        self.assertIsNone(cache.get(URL, SRC))

    def test_cache_bounded_and_does_not_renew_on_read(self):
        with patch.object(cache, "_MAX_CACHE_BYTES", 2 * len(self.body)):
            for i in range(3):
                cache.put(URL, SRC + str(i), self.body, {})
        self.assertIsNone(cache.get(URL, SRC + "0"))
        self.assertEqual(cache.get(URL, SRC + "1"), self.body)
        self.assertEqual(cache.get(URL, SRC + "2"), self.body)

    def test_direct_download_can_supply_later_read(self):
        self.get.return_value = SimpleNamespace(url=SRC, status=200, headers=self.headers, body=lambda: self.body)
        first, = sv.download_photo_urls([SRC], "r1", URL)
        second, = sv.download_photo_urls([SRC], "r2", URL)
        self.get.assert_called_once()
        self.assertNotEqual(first, second)

    def test_expired_private_or_redirected_replacement_invalidates_old_asset(self):
        for replacement in ({"Cache-Control":"private"}, {"Cache-Control":"max-age=1","age":"1"},
                            {"Expires":"Thu, 01 Jan 1970 00:00:00 GMT"}, {"Expires":"bad"},
                            SimpleNamespace(url=SRC + "other", headers={})):
            cache.put(URL, SRC, self.body, {})
            self.assertIsNotNone(cache.get(URL, SRC))
            cache.put(URL, SRC, self.body, replacement)
            self.assertIsNone(cache.get(URL, SRC))
        cache.put(URL, SRC, self.body, {})
        self.headers["cache-control"] = "no-store"
        self.simulate()
        self.assertIsNone(cache.get(URL, SRC))

    def test_mixed_gallery_requests_only_the_missing_asset(self):
        cache.put(URL, SRC, self.body, self.headers)
        missing = SRC + "&next=1"
        self.get.return_value = SimpleNamespace(status=200, headers=self.headers, body=lambda: self.body)
        sv.download_photo_urls([missing, SRC], "r1", URL)
        self.get.assert_called_once()
        self.assertEqual(self.get.call_args.args[0], missing)

    def test_partial_cache_stops_after_three_distinct_valid_images(self):
        urls = [SRC + "&id=" + str(i) for i in range(9)]
        cache.put(URL, urls[0], self.body, self.headers)
        cache.put(URL, urls[1], self.jpeg(53), self.headers)
        # 第一张新下载的图与缓存重复，第二张才补足三张有效图。
        self.get.side_effect = [SimpleNamespace(status=200, headers=self.headers, body=lambda: self.body),
                                SimpleNamespace(status=200, headers=self.headers, body=lambda: self.jpeg(77))]
        paths = sv.download_photo_urls(urls, "r1", URL)
        self.assertEqual(len(paths), 3)
        self.assertEqual([call.args[0] for call in self.get.call_args_list], urls[2:4])

    def test_cityfeet_listing_page_uses_watcher(self):
        ctx = Mock()
        ctx.new_page.return_value = self.page
        st = SimpleNamespace(pw=Mock(), extra={"edge_profile_listings": ctx})
        with (patch.object(browser, "_sync_route"), patch.object(browser, "_state", return_value=st),
              patch.object(browser, "_hide_edge_context"), patch.object(browser, "_minimize_chrome_window"),
              cache.collect(URL)):
            self.assertIs(browser.new_listing_page(), self.page)
            self.assertEqual(self.page.on.call_args.args[0], "requestfinished")
            browser.safe_close(self.page)

    def test_early_exit_removes_listener_even_if_page_was_not_closed(self):
        with self.assertRaises(RuntimeError), cache.collect(URL):
            cache.watch(self.page)
            raise RuntimeError("cancelled")
        self.page.remove_listener.assert_called_once()
        other = Mock()
        cache.watch(other)
        other.on.assert_not_called()

    def test_broken_cache_falls_back_and_shared_gallery_never_reads_it(self):
        cache._path().write_bytes(b"corrupt")
        self.get.return_value = SimpleNamespace(status=200, headers=self.headers, body=lambda: self.body)
        self.assertEqual(len(sv.download_photo_urls([SRC], "r1", URL)), 1)
        self.get.assert_called_once()
        with patch.object(cache, "get") as lookup, patch.object(cache, "put") as save:
            sv.download_photo_urls([SRC], "r2", URL, allow_rendered=False)
            lookup.assert_not_called()
            save.assert_not_called()
