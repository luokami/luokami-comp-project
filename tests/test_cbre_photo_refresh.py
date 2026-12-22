"""Regression: CBRE 80951 had a live gallery but no stored source photos."""
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import cbre


URL = ("https://www.cbre.com/properties/properties-for-lease/commercial-space/"
       "details/US-SMPL-80951/1451-river-park-drive-sacramento-ca-95815")
PHOTOS = [
    "https://www.cbre.com/resources/fileassets/US-SMPL-80951/807a4cc2/"
    "6febe346-b1d0-4d1c-b28d-0d807cc37248_Photo_1_large.jpg",
    "https://www.cbre.com/resources/fileassets/US-SMPL-80951/a752df90/"
    "71ecbfc8-e26a-4060-a664-29be5ef40dc7_Photo_2_large.jpg",
    "https://www.cbre.com/resources/fileassets/US-SMPL-80951/7dd35830/"
    "0368d347-c8f6-4d20-b6ce-a41d2efb5add_Photo_3_large.jpg",
]


class CbrePhotoRefreshTests(unittest.TestCase):
    def test_delayed_gallery_merges_without_duplicates(self):
        page = Mock(url=URL)
        page.evaluate.side_effect = [{"imgs": PHOTOS[:1]}, {"imgs": PHOTOS}]
        self.assertEqual(cbre._refresh_detail_photos(page, URL, PHOTOS[:1]), PHOTOS)
        page.wait_for_timeout.assert_called_once_with(400)

    def test_empty_gallery_is_bounded(self):
        page = Mock(url=URL)
        page.evaluate.return_value = {"imgs": []}
        self.assertEqual(cbre._refresh_detail_photos(page, URL, []), [])
        self.assertEqual(page.evaluate.call_count, 2)
        page.wait_for_timeout.assert_called_once_with(400)

    def test_existing_three_photos_need_no_wait_or_snapshot(self):
        page = Mock(url=URL)
        self.assertEqual(cbre._refresh_detail_photos(page, URL, PHOTOS), PHOTOS)
        page.evaluate.assert_not_called()
        page.wait_for_timeout.assert_not_called()

    def test_read_failure_preserves_existing_photos(self):
        page = Mock(url=URL)
        page.evaluate.side_effect = RuntimeError("page closed")
        self.assertEqual(cbre._refresh_detail_photos(page, URL, PHOTOS[:1]), PHOTOS[:1])
        self.assertEqual(page.evaluate.call_count, 1)

    def test_redirect_during_read_never_merges_other_listing(self):
        page = Mock(url=URL)

        def redirect(_):
            page.url = URL.replace("80951", "99999")
            return {"imgs": ["https://www.cbre.com/resources/fileassets/US-SMPL-99999/other.jpg"]}

        page.evaluate.side_effect = redirect
        self.assertEqual(cbre._refresh_detail_photos(page, URL, PHOTOS[:1]), PHOTOS[:1])
        self.assertEqual(page.evaluate.call_count, 1)

    def test_fetch_reads_gallery_again_after_contacts_load(self):
        body = ("1451 River Park Drive\nSacramento, CA 95815\nFor Lease\n"
                "Office For Lease\nLease Rate\n$1.80/sqft/mo\nSpaces Available\n"
                "Suite 205\n1,918 sqft\nStatus\nAvailable\nLease Type\nDirect")
        page = Mock(url=URL)
        ready = {"contacts": False}

        def evaluate(js):
            if js == cbre._DETAIL_JS:
                return {"text": body, "imgs": PHOTOS if ready["contacts"] else []}
            return body

        def reveal(_):
            ready["contacts"] = True
            return []

        page.evaluate.side_effect = evaluate
        with patch.object(cbre.browser, "new_page_in", return_value=page), \
                patch.object(cbre.browser, "safe_close"), patch.object(cbre, "_open"), \
                patch.object(cbre, "_reveal_contacts", side_effect=reveal), \
                patch.object(cbre, "supplement_phone"), patch.object(cbre, "extract_profile_url"):
            result = cbre.fetch_broker_info(URL)
        self.assertEqual(result["photo_urls"], PHOTOS)
        self.assertEqual(result["address"], "1451 River Park Drive, Sacramento, CA 95815")


if __name__ == "__main__":
    unittest.main()
