"""隔离模拟真实详情页的 requestfinished、页面关闭和图片取用顺序。"""
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image

import tests
from server import browser, config, loaded_photos as cache
from server.steps import streetview


LISTING = "https://www.cbre.com/properties/properties-for-lease/commercial-space/details/US-SMPL-5123/main"
SRC = "https://mediaassets.cbre.com/resources/fileassets/US-SMPL-5123/a/Photo_1.jpg?id=44&width=960"


class DetailReuseTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=root, DB_PATH=root/"test.db", SHOTS_DIR=root))
        self.enterContext(patch.object(streetview, "_HASH_DB", root/"hashes.json"))
        self.enterContext(patch.object(browser, "stop_requested", return_value=False))
        self.event = self.enterContext(patch.object(cache.request_log, "record_event"))
        out = io.BytesIO()
        sample = Image.effect_noise((640, 360), 30)
        sample.paste(45, (0, 0, 180, 360))
        sample.save(out, format="PNG")
        self.body = out.getvalue()
        self.page = Mock(url=LISTING.replace("/commercial-space/", "/office/"))
        self.info = dict(address="123 Main St", photo_urls=[SRC])
        self.images, self.text = Mock(), Mock()
        self.text.inner_text.return_value = "123 Main St"
        self.page.locator.side_effect = lambda name: self.text if name == "body" else self.images
        self.images.evaluate_all.return_value = [SRC]
        self.node = self.images.nth.return_value
        self.state = dict(src=SRC, visible=True, complete=True, width=960, height=600, uncovered=True)
        self.node.evaluate.return_value = self.state
        self.node.screenshot.return_value = self.body

    def request(self, src=SRC, status=200, headers=None, unavailable=False):
        response = SimpleNamespace(status=status, url=src, headers=headers or {"content-type": "image/png"},
                                   body=Mock(return_value=self.body))
        if unavailable:
            response.body.side_effect = OSError("released")
        return SimpleNamespace(frame=self.page.main_frame, resource_type="image", url=src,
                               sizes=lambda: {"responseBodySize": len(self.body)}, response=lambda: response)

    def load(self, *requests, final=None):
        with cache.collect(LISTING) as collector:
            cache.watch(self.page)
            for request in requests:
                self.page.on.call_args.args[1](request)
            cache.expect(self.page, self.info)
            browser.safe_close(self.page)
            collector.save(self.info if final is None else final)

    def test_one_body_for_three_sizes_and_no_second_request(self):
        request = self.request()
        self.info["photo_urls"] = [SRC, SRC.replace("960","640"), SRC.replace("960","480")]
        self.load(request)
        request.response().body.assert_called_once()
        with patch.object(streetview,"new_page") as new:
            paths = streetview.download_photo_urls(self.info["photo_urls"],"r71",LISTING)
        new.assert_not_called()
        self.assertEqual(len(paths),1)

    def test_closed_context_does_not_discard_cached_original(self):
        self.load(self.request())
        with patch.object(streetview,"new_page",side_effect=RuntimeError("context closed")) as new:
            paths = streetview.download_photo_urls([SRC,SRC.replace("Photo_1","Photo_2")],"r72",LISTING)
        new.assert_called_once()
        self.assertEqual(Path(paths[0]).read_bytes(),self.body)
        self.assertEqual(self.event.call_args.kwargs["outcome"],"partial")

    def test_target_precedes_other_resources_even_without_content_length(self):
        extra = [self.request(f"https://example.com/{i}.jpg") for i in range(105)]
        self.load(*extra, self.request())
        self.assertTrue(all(not r.response().body.called for r in extra))
        self.assertEqual(cache.get(LISTING, SRC), self.body)
        self.assertEqual(self.event.call_args.kwargs["origin_original"], 1)
        self.node.screenshot.assert_not_called()

    def test_variant_scope_and_exact_denial(self):
        for other in (SRC.replace("44", "55"), SRC.replace("5123", "9999"), SRC + "&token=abc"):
            self.load(self.request(other))
            self.assertIsNone(cache.get(LISTING, SRC))
        variant = self.request(SRC.replace("960", "640"))
        self.load(variant)
        self.assertEqual(cache.get(LISTING, SRC), self.body)
        self.load(variant, self.request(status=403))
        self.assertIsNone(cache.get(LISTING, SRC))
        self.node.screenshot.assert_not_called()

    def test_rendered_fallback_no_navigation_and_separate_storage(self):
        self.load(self.request(unavailable=True))
        self.assertIsNone(cache.get(LISTING, SRC))
        self.assertEqual(cache.get_rendered(LISTING, SRC), self.body)
        self.assertEqual(self.event.call_args.kwargs["origin_rendered"], 1)
        self.page.goto.assert_not_called()
        self.node.screenshot.assert_called_once()
        self.load(self.request())
        self.assertIsNone(cache.get_rendered(LISTING, SRC))
        self.assertEqual(cache.get(LISTING, SRC), self.body)

    def test_invalid_gallery_or_cache_headers_do_not_screenshot(self):
        for issue in ("shared_gallery", "blocked", "unverified_address", "requires_verification"):
            self.info[issue] = True
            self.load(self.request(unavailable=True))
            self.info.pop(issue)
        for policy in ("no-store", "private", "no-cache"):
            self.load(self.request(unavailable=True, headers={"content-type":"image/png","cache-control":policy}))
        self.load(self.request(status=429, unavailable=True))
        self.text.inner_text.return_value = "Verify you are human"
        self.load(self.request(unavailable=True))
        self.node.screenshot.assert_not_called()
        self.assertFalse(cache._path().exists())

    def test_preloaded_screenshot_is_saved_as_rendered_without_opening_page(self):
        self.load(self.request(unavailable=True))
        with (patch.object(streetview, "new_page", side_effect=AssertionError("unexpected navigation")),
              patch.object(streetview, "stop_requested", return_value=False)):
            path, = streetview.download_photo_urls([SRC], "r16", referer=LISTING, limit=1)
        self.assertIn("r16_photo_rendered", Path(path).name)
        self.assertEqual(Path(path).read_bytes(),self.body)
        self.assertTrue(any(c.kwargs.get("origin_rendered") == 1 and c.kwargs["stage"] == "photo_cache"
                            for c in self.event.call_args_list))

    def test_redirect_obscured_or_changed_image_discarded(self):
        self.node.evaluate.return_value = dict(self.state, uncovered=False)
        self.load(self.request(unavailable=True))
        self.node.screenshot.assert_not_called()
        self.node.evaluate.side_effect = [self.state, dict(self.state, src=SRC+"1")]
        self.load(self.request(unavailable=True))
        self.node.screenshot.assert_called_once()
        self.load(self.request(), final=dict(self.info, is_campus=True))
        self.page.url = LISTING.replace("5123", "9999")
        self.load(self.request())
        self.assertFalse(cache._path().exists())
