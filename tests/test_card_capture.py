"""只使用本地合成截图、DOM 和卡片，不启动网站或模型。"""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import tests
from PIL import Image
from server import card_capture as cc
from server.steps import listing_access


URL = "https://www.cityfeet.com/cont/listing/test/12345"
ADDRESS = "101 Main Street, Sacramento, CA 95814"
TEXT = "For Lease\n101 Main St\nSacramento, CA 95814\nRetail\n$1590/MO"


class CardCaptureTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(cc.config, "SHOTS_DIR", root))
        self.path = str(root / "list.png")
        screen = Image.new("RGB", (1200, 800), "white")
        screen.paste("red", (40, 80, 440, 280))
        screen.save(self.path)
        self.item = dict(url=URL, text=TEXT, rect=[20, 40, 220, 140])
        self.layout = dict(w=600, h=400, cards=[self.item])
        self.capture = Mock(return_value=self.path)
        self.page = Mock()
        self.layout_call = self.page.locator.return_value.evaluate
        self.layout_call.return_value = self.layout
        self.candidate = dict(address=ADDRESS, listing_url=URL)
        self.result = dict(candidates=[self.candidate], status="pass", screenshot=self.path)

    def run_capture(self):
        with cc.enabled() as frames:
            self.assertEqual(cc.shot(self.capture, self.page, "listing", pending_fonts=True), self.path)
            frames.attach(self.result)
        return self.candidate.get("_screen_card")

    def test_partial_render_crops_matched_cards_only(self):
        self.result.update(status="warn", missing_cards=2)
        self.assertTrue(self.run_capture())
        self.candidate.pop("_screen_card")
        self.result.update(requires_verification=True)
        self.assertIsNone(self.run_capture())

    def test_single_shot_density_and_exact_crop(self):
        card = self.run_capture()
        self.capture.assert_called_once_with(self.page, "listing", pending_fonts=True)
        self.assertEqual(card["text"], TEXT)
        self.assertEqual(card["url"], URL)
        self.assertEqual(set(card), {"image", "text", "url"})
        with Image.open(BytesIO(card["image"])) as image:
            self.assertEqual(image.size, (400, 200))
            self.assertEqual(image.format, "JPEG")
            self.assertGreater(image.getpixel((12, 12))[0], 245)
            self.assertLess(image.getpixel((12, 12))[1], 10)

    def test_no_matching_url_address_or_unit_skips_without_deleting(self):
        for address, url in [(ADDRESS, URL+"1"), (ADDRESS, URL+"?unit=3"),
                             ("201 Main St, Sacramento, CA 95814", URL),
                             ("101 Main St, Sacramento, CA 95821", URL),
                             ("101 Main St Ste 101, Sacramento, CA 95814", URL)]:
            self.candidate.update(address=address, listing_url=url)
            self.assertIsNone(self.run_capture())
            self.assertEqual(self.result["candidates"], [dict(address=address, listing_url=url)])

    def test_page_moves_crop_border_ambiguous_or_invalid(self):
        other = dict(self.layout, cards=[dict(self.item, rect=[20, 41, 220, 141])])
        self.layout_call.side_effect = [self.layout, other]
        self.assertIsNone(self.run_capture())
        self.layout_call.side_effect = None
        self.item["text"] += "\n55 Main St, Sacramento, CA 95814"
        self.assertIsNone(self.run_capture())
        self.item.update(text=TEXT, rect=[-3, 0, 300, 222])
        self.assertIsNone(self.run_capture())

    def test_disabled_thread_nested_scope_and_dom_error(self):
        cc.shot(self.capture, self.page, "plain")
        with cc.enabled() as frames, ThreadPoolExecutor(1) as pool:
            pool.submit(cc.shot, self.capture, self.page, "detached").result(timeout=2)
            self.page.locator.assert_not_called()
            self.layout_call.side_effect = RuntimeError("lost context")
            self.assertEqual(cc.shot(self.capture, self.page, "timeout"), self.path)
            frames.attach(self.result)
        self.assertNotIn("_screen_card", self.candidate)
        self.assertEqual(self.capture.call_count, 3)

    def test_missing_corrupt_blocked_or_stale_image(self):
        self.result["blocked"] = True
        self.assertIsNone(self.run_capture())
        self.result.pop("blocked")
        self.result["screenshot"] = "stale.png"
        self.assertIsNone(self.run_capture())
        self.result["screenshot"] = self.path
        Path(self.path).write_bytes(b"invalid")
        self.assertIsNone(self.run_capture())
        Path(self.path).unlink()
        self.assertIsNone(self.run_capture())

    def test_card_count_is_bounded_without_truncating_candidates(self):
        cards = [dict(self.item, url=URL+str(i)) for i in range(14)]
        self.layout["cards"] = cards
        rows = [dict(address=ADDRESS, listing_url=c["url"]) for c in cards]
        self.result["candidates"] = rows
        self.run_capture()
        self.assertEqual(len(rows), 14)
        self.assertEqual(sum("_screen_card" in r for r in rows), 12)
        self.assertTrue(all(len(r["_screen_card"]["image"]) <= 200000 for r in rows[:12]))
        self.capture.assert_called_once()

    def test_cityfeet_integration_reuses_search_archive(self):
        self.page.url = "https://www.cityfeet.com/search"
        self.page.evaluate.side_effect = ["listed", [self.item], "listed", [self.item]]
        self.page.title.return_value = "For lease"
        with (patch.object(listing_access.browser, "stop_requested", return_value=False),
              patch.object(listing_access.browser, "shot", self.capture),
              patch.object(listing_access.browser, "goto_retry", return_value=Mock(status=200)),
              cc.enabled() as frames):
            cards, meta = listing_access.search_page(self.page, "CityFeet", self.page.url, "cards", "tag")
            self.assertEqual(len(cards), 1)
            frames.attach(dict(self.result, **meta))
        self.capture.assert_called_once()
        self.assertIn("_screen_card", self.candidate)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js")
    def test_dom_rejects_adjacent_links_overlays_and_offscreen(self):
        js = """
        const assert = require('node:assert/strict');
        const location = new URL('https://www.cityfeet.com/search');
        const innerWidth = 600, innerHeight = 400;
        const a = new URL('/cont/listing/one/100', location);
        const b = new URL('/cont/listing/two/101', location);
        const body = {querySelectorAll: () => [a]};
        const parent = {querySelectorAll: () => [a], matches: () => false,
          parentElement: body, querySelector: () => null, contains: e => e === a,
          innerText:'101 Main St, Reno, NV 89501', getBoundingClientRect: () =>
            ({left:0,top:10,right:320,bottom:240,width:320,height:230})};
        Object.assign(a, {parentElement:parent, matches: () => false, closest: () => null,
          getBoundingClientRect: () => ({width:10,height:10})});
        const document = {elementFromPoint: () => a};
        const get = """ + cc._LAYOUT + """;
        assert.equal(get(body).cards[0].url, a.href);
        parent.querySelectorAll = () => [a,b];
        assert.equal(get(body).cards.length, 0);
        parent.querySelectorAll = () => [a];
        document.elementFromPoint = () => null;
        assert.equal(get(body).cards.length, 0);
        document.elementFromPoint = () => a;
        parent.getBoundingClientRect = () => ({left:-8,top:0,right:300,bottom:100,width:308,height:100});
        assert.equal(get(body).cards.length, 0);
        """
        subprocess.run(["node", "-e", js], check=True, timeout=5)
