"""Offline OfficeSpace and Crexi gallery ownership and size selection."""
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

import tests
from server.steps import crexi, officespace


OFFICE = "https://www.officespace.com/ca/irvine/123456-10-example-ave"
CREXI = "https://www.crexi.com/lease/properties/123456/example"
PHOTO = "https://images.officespace.com/images/12/r/1400/s/asset.jpg"
ASSET = "https://www.crexi.com/images/width=960/lease-assets/123456/main.jpg"


def proxy(url):
    return "https://www.officespace.com/api/image?" + urlencode({"url": url})


class GalleryOwnership(unittest.TestCase):
    def setUp(self):
        self.page = Mock()
        self.page.title.return_value = "Office for lease"
        self.enterContext(patch.object(crexi.browser, "new_page", return_value=self.page))
        self.enterContext(patch.object(officespace.browser, "new_page_in", return_value=self.page))
        self.enterContext(patch.object(crexi.browser, "goto_retry", return_value=Mock(status=200)))
        self.enterContext(patch.object(crexi.browser, "safe_close"))

    def assert_discarded(self, result):
        self.assertTrue(result.get("gone") or result.get("blocked"), result)
        for key in ("photo_urls", "address", "price", "area", "agent", "phone", "spaces", "profile_url"):
            self.assertFalse(result.get(key), key)

    def test_larger_office_image_wins_without_reordering_or_losing_late_upgrade(self):
        other = [PHOTO.replace("/12/", f"/{n}/") for n in range(13, 21)]
        small = PHOTO.replace("/1400/", "/320/")
        for first, last in ((small, proxy(PHOTO)), (proxy(small), PHOTO), (PHOTO, proxy(small))):
            with self.subTest(first=first, last=last):
                result = officespace._gallery_urls([first, *other, last])
                self.assertEqual(result, [last if "320" in first else first, *other[:7]])

    def test_invalid_urls_cannot_hide_a_later_valid_photo(self):
        self.assertEqual(officespace._gallery_urls(None), [])
        urls = [None, "", "https://[", PHOTO.replace("1400", "240"),
                proxy(PHOTO.replace("officespace.com", "example.org")), PHOTO]
        self.assertEqual(officespace._gallery_urls(urls), [PHOTO])
        for module in (officespace, crexi):
            for url in ("", None, "https://["):
                self.assertEqual(module.fetch_broker_info(url)["photo_urls"], [])
        crexi.browser.new_page.assert_not_called()
        officespace.browser.new_page_in.assert_not_called()

    def test_crexi_unidentifiable_detail_and_timeout_are_failures(self):
        invalid = crexi.fetch_broker_info("https://www.crexi.com/listing/abc")
        self.assertEqual(invalid["status"], "fail")
        crexi.browser.new_page.assert_not_called()
        crexi.browser.goto_retry.side_effect = TimeoutError()
        result = crexi.fetch_broker_info(CREXI)
        self.assertEqual(result["status"], "fail")
        self.assertFalse(result["address"] or result["photo_urls"] or result["price"])
        crexi.browser.goto_retry.assert_called_once()
        crexi.browser.safe_close.assert_called_once_with(self.page)

    def test_office_late_redirect_discards_fields_and_photos(self):
        self.page.evaluate.return_value = {
            "text": "10 Example Ave, Irvine, CA 92614\nSize\n900 SF\nPrice\n$1200/MO",
            "imgs": [PHOTO]}
        for final in (OFFICE.replace("123456", "123457"), OFFICE.replace("officespace.com", "example.org"), ""):
            self.page.url = OFFICE

            def gallery(urls):
                self.page.url = final
                return urls

            with self.subTest(final=final), patch.object(officespace, "_gallery_urls", side_effect=gallery):
                self.assert_discarded(officespace.fetch_broker_info(OFFICE))

    def test_office_gallery_failure_does_not_return_partial_price_or_address(self):
        self.page.url = OFFICE
        self.page.evaluate.return_value = {
            "text": "10 Example Ave, Irvine, CA 92614\nSize\n900 SF\nPrice\n$1200/MO",
            "imgs": [PHOTO]}
        with patch.object(officespace, "_gallery_urls", side_effect=RuntimeError("closed")):
            result = officespace.fetch_broker_info(OFFICE)
        self.assertEqual(result["status"], "fail")
        self.assertFalse(result["price"] or result["address"] or result["spaces"] or result["photo_urls"])

    def test_crexi_missing_or_unreadable_gallery_never_returns_foreign_images(self):
        self.page.url = ""
        self.page.evaluate.return_value = [ASSET]
        self.assertEqual(crexi._photo_urls(self.page), [])
        self.page.url = CREXI
        self.assertEqual(crexi._photo_urls(self.page, expected_id="123457"), [])
        self.page.evaluate.side_effect = RuntimeError("Execution context was destroyed")
        self.assertEqual(crexi._photo_urls(self.page), [])

    def test_crexi_late_redirect_discards_the_entire_listing(self):
        for final in (CREXI.replace("123456", "123457"), CREXI.replace("crexi.com", "example.org"), ""):
            self.page.url = CREXI

            def evaluate(script):
                if script == crexi._PHOTOS_JS:
                    self.page.url = final
                    return [ASSET.replace("123456", "123457"), ASSET]
                if script == crexi._DETAIL_JS:
                    return {"h1": "10 Example Ave", "spaces": ["Suite 5\n$1200/MO\n900 SF"]}
                return 1

            self.page.evaluate.side_effect = evaluate
            with self.subTest(final=final):
                self.assert_discarded(crexi.fetch_broker_info(CREXI))

    def test_crexi_canonical_slug_is_same_listing_even_after_loading_images(self):
        self.page.url = CREXI

        def evaluate(script):
            if script == crexi._PHOTOS_JS:
                self.page.url = CREXI.replace("/example", "/canonical?ref=map")
                return [ASSET.replace("123456", "123457"), ASSET]
            if script == crexi._DETAIL_JS:
                return {"h1": "10 Example Ave", "spaces": ["Suite 5\n$1200/MO\n900 SF"]}
            return 1

        self.page.evaluate.side_effect = evaluate
        result = crexi.fetch_broker_info(CREXI)
        self.assertEqual(result["photo_urls"], [ASSET])
        self.assertEqual(result["address"], "10 Example Ave")
