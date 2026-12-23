"""LoopNet 列表读卡，完全离线。"""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import tests
from PIL import Image
from server.steps import loopnet, streetview


ADDRESS = "1318 Pacific Ave, Venice, CA 90291"
LINK = "https://www.loopnet.com/Listing/1318-Pacific-Ave/92839/"
PHOTO = "https://images1.loopnet.com/images/photo.jpg"
TEXT = "1318 Pacific Ave\nVenice, CA 90291\nOffice · $56.16 SF/YR\n1,057 SF · 1 Space"


class LoopnetCards(unittest.TestCase):
    def setUp(self):
        self.page = Mock(url=loopnet._search_url("Venice", "CA", 0, 5000, 1))
        self.enterContext(patch.object(loopnet.browser, "new_listing_page", return_value=self.page))
        self.enterContext(patch.object(loopnet.browser, "stop_requested", return_value=False))
        self.enterContext(patch.object(loopnet.browser, "safe_close"))
        self.enterContext(patch.object(loopnet, "_throttle"))
        self.enterContext(patch.object(loopnet, "_parse_total_pages", return_value=19))
        self.enterContext(patch.object(loopnet.paginate, "check", return_value={"page_ok": True}))
        self.card = dict(url=LINK, text=TEXT, agent="Jake Zacuto")
        self.rendered = dict(self.card, photo=PHOTO, photo_index=0)
        self.page.evaluate.return_value = [self.rendered]
        self.request = Mock(url=PHOTO, resource_type="image")
        self.response = self.request.response.return_value
        self.response.status, self.response.url, self.response.headers = 200, PHOTO, {}
        self.response.body.return_value = b"photo"

    def search(self, cards):
        with patch.object(loopnet.listing_access, "search_page", return_value=(cards, {"http_status": 200})):
            return loopnet.search_candidates("Venice", "CA", 0, 5000)

    def test_address_interval_and_split(self):
        self.assertEqual(self.search([self.card])["candidates"][0]["use_type"], "Office")
        parse = lambda s: loopnet._parse_address(s, "Los Angeles", "CA")
        self.assertEqual(parse("6910–6912 Santa Monica Blvd, Los Angeles, CA 90038"),
                         "6910-6912 Santa Monica Blvd, Los Angeles, CA 90038")
        self.assertEqual(parse(TEXT), ADDRESS)
        self.assertFalse(parse("1318 Pacific Ave\nOffice\nVenice, CA 90291"))
        self.assertFalse(parse(TEXT + "\n35 Main St, Venice, CA 90291"))

    def test_partial_mixed_city_and_price(self):
        bad = dict(url=LINK + "2", text="No address, Venice, CA 90291")
        outside = dict(url=LINK + "3", text="1418 7th St, Santa Monica, CA 90401")
        result = self.search([bad, outside, self.card])
        self.assertEqual(result["skipped_count"], 1)
        self.assertFalse(result["parse_failed"])
        item, = result["candidates"]
        self.assertEqual((item["address"], item["price"], item["area"], item["agent"]),
                         (ADDRESS, "$56.16 SF/YR", "1057", "Jake Zacuto"))
        self.assertTrue(self.search([bad, outside])["parse_failed"])
        self.assertTrue(self.search([outside])["filtered"])
        self.assertFalse(self.search([outside])["parse_failed"])

    def test_loaded_image_and_evidence(self):
        with io.BytesIO() as buf:
            Image.linear_gradient("L").resize((420, 250)).convert("RGB").save(buf, "JPEG")
            self.response.body.return_value = buf.getvalue()
        self.page.on.side_effect = lambda event, listener: listener(self.request)
        item, = self.search([self.card])["candidates"]
        self.assertEqual(item["_loopnet_card"]["image"], self.response.body.return_value)
        self.page.locator.assert_not_called()
        with tempfile.TemporaryDirectory() as tmp, patch.object(loopnet.config, "SHOTS_DIR", Path(tmp)), \
                patch.object(streetview, "_is_shared_photo", return_value=False):
            path = Path(loopnet.save_card_photo(item, ADDRESS, 56))
            self.assertTrue(path.name.startswith("r56_photo_rendered"))
            self.assertEqual(path.read_bytes(), self.response.body.return_value)
            self.assertNotIn("_loopnet_card", item)

    def test_link_count_independent_of_zip_filter(self):
        self.page.evaluate.side_effect = lambda js, *args: (
            ["92839", "182", "182", "183"] if js == loopnet._LISTING_IDS_JS else [])
        result = self.search([self.card])
        self.assertEqual(result["skipped_listing_ids"], ["182", "183"])
        self.assertEqual(result["skipped_count"], 2)
        self.assertEqual(len(result["candidates"]), 1)
        self.assertFalse(result["parse_failed"])
        self.assertFalse(result["filtered"])
        bad = dict(status="fail", http_status=200, retryable=True, candidates=[])
        with patch.object(loopnet.listing_access, "search_page", return_value=([], bad)):
            result = loopnet.search_candidates("Venice", "CA", 0, 5000)
        self.assertTrue(result["parse_failed"])
        self.assertEqual(result["skipped_count"], 3)
        self.assertFalse(result.get("empty"))

    def test_no_cross_card_capture(self):
        for mismatch in (dict(photo="https://images1.loopnet.com/placeholder.jpg"),
                         dict(photo="https://loopnet.com.attacker.example/img.jpg"),
                         dict(text="21 Eliot St, Venice, CA 90291"),
                         dict(url=LINK.replace("92839", "1"))):
            self.page.evaluate.return_value = [dict(self.rendered, **mismatch)]
            loopnet._capture_cards(self.page, [self.card], {PHOTO: self.request}, "Venice", "CA", 3)
            self.assertNotIn("_loopnet_card", self.card)
        self.page.evaluate.return_value = [self.rendered, dict(self.rendered, url=LINK + "2")]
        loopnet._capture_cards(self.page, [self.card], {PHOTO: self.request}, "Venice", "CA", 3)
        self.response.body.assert_not_called()

    def test_element_fallback_requires_stable_uncovered_image(self):
        image = self.page.locator.return_value.nth.return_value
        state = dict(src=PHOTO, visible=True, complete=True, uncovered=True)
        image.evaluate.side_effect = [state, dict(state, src="other")]
        image.screenshot.return_value = b"screen"
        self.assertNotIn("_loopnet_card", self.search([self.card])["candidates"][0])
        image.evaluate.side_effect = [dict(state, uncovered=False)]
        self.assertNotIn("_loopnet_card", self.search([self.card])["candidates"][0])
        image.evaluate.side_effect = [state, state]
        self.assertEqual(self.search([self.card])["candidates"][0]["_loopnet_card"]["image"], b"screen")

    def test_same_asset_or_same_bytes_neither_card_can_keep_photo(self):
        other = dict(self.card, url=LINK.replace("92839", "1"), text=TEXT.replace("1318", "1319"))
        for second in (PHOTO + "?w=600", PHOTO.replace("photo.jpg", "other.jpg")):
            with self.subTest(second=second):
                first = PHOTO + "?w=500"
                self.page.evaluate.return_value = [dict(self.rendered, photo=first), dict(other, photo=second)]
                with patch.object(loopnet, "_card_pixels", return_value=b"same") as pixels:
                    loopnet._capture_cards(self.page, [self.card, other], {}, "Venice", "CA", 1)
                    self.assertEqual(pixels.call_count, 0 if "?w=" in second else 2)
                self.assertNotIn("_loopnet_card", self.card)
                self.assertNotIn("_loopnet_card", other)

    def test_image_identity_rechecked_after_detail(self):
        with patch.object(streetview, "_save_photo") as save:
            for changes in (dict(address="1318 Pacific Ave Ste 33, Venice, CA 90291"),
                            dict(address="1319 Pacific Ave, Venice, CA 90291"),
                            dict(url=LINK+"2"), dict(image=b"x" * (loopnet._CARD_BYTES + 1))):
                source = dict({"address": ADDRESS, "url": LINK, "image": b"pic"}, **changes)
                self.assertFalse(loopnet.save_card_photo(dict(_loopnet_card=source, listing_url=LINK),
                                                        ADDRESS, 123))
            save.assert_not_called()
