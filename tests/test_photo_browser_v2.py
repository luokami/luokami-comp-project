"""离线模拟 CBRE 原始响应已释放，真实浏览器截取当前单图，关闭后仍可复用。"""
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from PIL import Image
from playwright.sync_api import sync_playwright
from tests.test_inline_pool import EDGE
from tests.test_detail_photo_reuse import LISTING, SRC
from server import config, loaded_photos, store, browser, card_capture, pipeline
from server.steps import streetview
from server.shot_paths import listing_photos


@skipUnless(EDGE.is_file(), "需要 Edge")
class PhotoBrowserTests(TestCase):
    def test_listing_screenshot_uses_only_photo_and_keeps_it_on_failure(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=root, DB_PATH=root/"offline.db", SHOTS_DIR=root))
        self.enterContext(patch.object(streetview,"_HASH_DB",root/"hashes.json"))
        self.enterContext(patch.object(browser,"stop_requested",return_value=False))
        self.enterContext(patch.object(streetview,"stop_requested",return_value=False))
        self.enterContext(patch.object(loaded_photos.request_log,"_write"))
        address = "123 Main St, Austin, TX 78701"
        card = dict(listing_url=LISTING,address=address,source="cbre")
        data = io.BytesIO()
        pic = Image.effect_noise((640,360),50)
        pic.paste(45,(0,0,210,360))
        pic.save(data,format="PNG")
        def route(req):
            if req.request.url == SRC:
                return req.fulfill(content_type="image/png",body=data.getvalue())
            if req.request.url == "https://www.cbre.com/search":
                html = (f'<article style="width:640px"><a href="{LISTING}">'
                        f'<img style="display:block" src="{SRC}"><div>{address}</div></a></article>')
                return req.fulfill(content_type="text/html",body=html)
            return req.abort()
        with sync_playwright() as pw:
            with pw.chromium.launch(executable_path=str(EDGE),headless=True) as edge:
                ctx = edge.new_context(offline=True,service_workers="block")
                ctx.route("**/*",route)
                page = ctx.new_page()
                page.goto("https://www.cbre.com/search",timeout=6000)
                with card_capture.enabled() as captured:
                    path = card_capture.shot(browser.shot,page,"offline")
                    captured.attach(dict(status="pass",candidates=[card],screenshot=path))
        self.assertIn("_listing_card_photo",card)
        paths = pipeline._saved_card_photos(card,"cbre",address,73,lambda *args:None)
        self.assertEqual(len(paths),1)
        with Image.open(paths[0]) as saved:
            self.assertEqual(saved.size,(640,360))
        with patch.object(streetview,"new_page",side_effect=RuntimeError("context closed")):
            self.assertEqual(streetview.download_photo_urls([SRC],"r73",LISTING,existing=paths),paths)

    def test_closed_page_single_image_persists_without_another_download(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=root, DB_PATH=root/"offline.db", SHOTS_DIR=root))
        self.enterContext(patch.object(streetview, "_HASH_DB", root/"hash.json"))
        self.enterContext(patch.object(browser, "stop_requested", return_value=False))
        self.enterContext(patch.object(streetview, "stop_requested", return_value=False))
        events = self.enterContext(patch.object(loaded_photos.request_log, "_write"))
        store.init_db()
        address = "123 Main St, Austin, TX 78701"
        rid = store.insert_record(dict(address=address, source="cbre", listing_url=LISTING, conclusion="待重试"))
        pic = Image.effect_noise((640,360),45)
        pic.paste(45,(0,0,180,360))
        data = io.BytesIO()
        pic.save(data,format="PNG")
        seen = []
        def route(req):
            seen.append(req.request.url)
            if seen[-1] == LISTING:
                return req.fulfill(content_type="text/html",body=f'<main>{address}<img style="display:block" src="{SRC}"></main>')
            if seen[-1] == SRC:
                return req.fulfill(content_type="image/png",body=data.getvalue(),headers={"cache-control":"public,max-age=1800"})
            return req.abort()
        with sync_playwright() as pw:
            with pw.chromium.launch(executable_path=str(EDGE),headless=True) as edge:
                ctx = edge.new_context(offline=True,service_workers="block")
                ctx.route("**/*",route)
                with loaded_photos.collect(LISTING) as collector:
                    page = loaded_photos.watch(ctx.new_page())
                    page.goto(LISTING,timeout=6000)
                    info = dict(address=address,photo_urls=[SRC])
                    loaded_photos.expect(page,info)
                    with patch.object(loaded_photos,"_read_body",return_value=None):
                        loaded_photos.before_close(page)
                    page.close()
                    collector.save(info)
        self.assertEqual(seen.count(SRC),1)
        self.assertEqual(seen.count(LISTING),1)
        self.assertIsNotNone(loaded_photos.get_rendered(LISTING,SRC))
        with patch.object(streetview,"new_page",side_effect=AssertionError("禁止重新导航")):
            paths = streetview.download_photo_urls([SRC],f"r{rid}",LISTING)
        self.assertEqual(len(paths),1)
        self.assertIn("_photo_rendered",Path(paths[0]).name)
        with Image.open(paths[0]) as saved:
            self.assertEqual(saved.size,(640,360))
        store.update_record(rid,screenshots=paths)
        loaded_photos.forget(LISTING,SRC)
        self.assertEqual(listing_photos(rid,store.get_record(rid)["screenshots"]),paths)
        summary = events.call_args.args[0]
        self.assertEqual((summary["request_count"],summary["cache_hits"]),(0,1))
