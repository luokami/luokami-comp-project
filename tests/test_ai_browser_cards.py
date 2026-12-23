"""离线复用列表裁图和原文，不发起网络请求。"""
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import tests
from PIL import Image
from server import card_capture, card_rescue
from server.steps import loopnet, crexi


class MissingCards(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(card_capture.config, "SHOTS_DIR", root))
        self.path = str(root / "page.png")
        Image.new("RGB", (900, 600), "red").save(self.path)
        self.page = Mock()
        self.text = "1433 Main Street\nLos Angeles, CA 90011\nOffice"
        self.url = "https://www.loopnet.com/Listing/example/1234/"

    def run_card(self, url, ident, visible=True, **metadata):
        item = dict(url=url, text=self.text, rect=[20, 30, 290, 190])
        self.page.locator.return_value.evaluate.return_value = dict(
            w=900, h=600, cards=[item] if visible else [])
        with card_rescue.collecting() as evidence, card_capture.enabled() as captured:
            shot = Mock(return_value=self.path)
            card_capture.shot(shot, self.page, "offline")
            card_capture.missing(ident, item)
            result = dict(status="pass", candidates=[], screenshot=self.path, skipped_listing_ids=[ident])
            captured.attach({**result, **metadata})
            shot.assert_called_once()
        return evidence

    def test_crop_and_source_ids(self):
        for source, path, key in (
                ("loopnet", "/Listing/main/1234/", "1234"),
                ("officespace", "/ca/los-angeles/1234-main", "1234"),
                ("commercialsearch", "/commercial-property/us/ca/main/", "canonical"),
                ("commercialcafe", "/commercial-property/us/ca/main/", ""),
                ("cityfeet", "/cont/listing/main/1234", ""),
                ("cbre", "/properties/details/US-1234/main", ""),
                ("crexi", "/lease/properties/1234/main", "")):
            url = "https://www." + source + ".com" + path
            ident = url.rstrip("/") if key == "canonical" else key or url
            self.assertEqual(card_rescue.identity(source, url), ident)
            text, image = self.run_card(url, ident)[url]
            self.assertEqual(text, self.text)
            self.assertEqual(Image.open(BytesIO(image)).size, (270, 160))

    def test_only_unresolved(self):
        for metadata in ({"blocked": True}, {"page_ok": False}, {"status": "fail"},
                         {"skipped_listing_ids": []}, {"candidates": [{"listing_url": self.url}]}):
            self.assertFalse(self.run_card(self.url, "1234", **metadata))
        self.assertEqual(self.run_card(self.url, "1234", False)[self.url], (self.text, b""))

    def test_loopnet_unparsed_dom_no_extra_request(self):
        self.page.evaluate.side_effect = lambda script, *args: (
            [dict(id="1234", url=self.url, text=self.text)] if script == loopnet._LISTING_IDS_JS else [])
        meta = dict(status="fail", http_status=200, candidates=[], retryable=True)
        self.page.url = loopnet._search_url("Los Angeles", "CA", 0, 5000, 1)
        with patch.object(loopnet.browser, "new_listing_page", return_value=self.page), \
                patch.object(loopnet.browser, "safe_close"), patch.object(loopnet, "_throttle"), \
                patch.object(loopnet.listing_access, "search_page", return_value=([], meta)) as read, \
                card_rescue.collecting() as evidence, card_capture.enabled() as capture:
            result = loopnet.search_candidates("Los Angeles", "CA", 0, 5000)
            capture.attach(result)
        read.assert_called_once()
        self.assertTrue(result["rescue_address_only"])
        self.assertEqual(result["skipped_listing_ids"], ["1234"])
        self.assertEqual(evidence[self.url], (self.text, b""))

    def test_crexi_json_no_reconstructed_city(self):
        response = dict(status=200, text='{"items":[{"id":"lease-1234","urlSlug":"main",'
                        '"address":[{"streetAddress":"1433 Main Street","stateCode":"CA"}]}],"totalCount":1}')
        with patch.object(crexi, "_api_page"), patch.object(crexi, "_api_search", return_value=response), \
                card_rescue.collecting() as evidence, card_capture.enabled() as capture:
            result = crexi.search_candidates("Los Angeles", "CA", 0, 5000)
            capture.attach(result)
        self.assertEqual(list(evidence.values()), [("1433 Main Street\nCA", b"")])
        self.assertTrue(result["rescue_address_only"])
