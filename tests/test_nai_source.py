import unittest
from collections import deque
from pathlib import Path
from unittest.mock import patch

from server.steps import nai
from server.terms_quality import assess_terms

FIXTURES = Path(__file__).parent / "fixtures" / "new_sources_cimls_nai"
INDEX = (FIXTURES / "nai-locations.xml").read_text(encoding="utf-8")
DETAIL = (FIXTURES / "nai-851.html").read_text(encoding="utf-8")
URL = "https://nainorcal.com/properties/851-irwin-st-san-rafael-lease/"


class NaiSource(unittest.TestCase):
    def test_embedded_sale_and_gallery_address_conflicts_do_not_supply_evidence(self):
        changed = DETAIL.replace('"type":"lease"', '"type":"sale"')
        self.assertTrue(nai._parse_detail(changed, URL)["unverified_address"])
        changed = DETAIL.replace('data-elementor-lightbox-title="851 Irwin St"',
                                 'data-elementor-lightbox-title="999 Other St"')
        self.assertEqual(nai._parse_detail(changed, URL)["photo_urls"], [])

    def setUp(self):
        cache = patch.object(nai, "_INDEX", (0, ()))
        cache.start()
        self.addCleanup(cache.stop)

    def test_real_index_and_detail_and_region(self):
        with patch.object(nai, "_read", side_effect=[(INDEX, None), (DETAIL, None)]) as read:
            page = nai.search_candidates("San Rafael", "CA", 0, 5000)
            self.assertEqual(len(page["candidates"]), 1)
            row = page["candidates"][0]
            self.assertEqual(row["listing_url"], URL)
            self.assertEqual(row["area"], "1,775 SF")
            self.assertEqual(row["building_sf"], 29923)
            self.assertEqual(assess_terms(row)["base_monthly"], 5058.75)
            self.assertEqual(row["available_date"], "")
            self.assertEqual(row["_preloaded_detail"]["raw_price"], "$2.85 SF/month (MG)")
            self.assertTrue(nai.search_candidates("San Rafael", "TX", 0, 5000)["empty"])
            self.assertTrue(nai.search_candidates("Santa Fe", "CA", 0, 5000)["empty"])
            self.assertEqual(read.call_count, 2)

    def test_broker_and_gallery_isolation(self):
        row = nai._parse_detail(DETAIL, URL)
        self.assertEqual(row["contacts"][0]["phone"], "")
        self.assertEqual((row["agent"], row["phone"], row["email"]),
                         ("Seth Hubbert", "+15103329389", "shubbert@nainorcal.com"))
        self.assertEqual(len(row["photo_urls"]), 1)
        changed = DETAIL.replace("mailto:shubbert@", "hidden:shubbert@")
        self.assertEqual(nai._parse_detail(changed, URL)["contacts"][1]["email"], "")

    def test_no_sale_other_use_or_wrong_building(self):
        self.assertTrue(nai._parse_detail(DETAIL.replace("For lease", "For sale"), URL)["gone"])
        self.assertTrue(nai._parse_detail(DETAIL.replace("Office (Office Building)", "Retail"), URL)["excluded"])
        medical = DETAIL.replace("Office (Office Building)", "Office (Medical Office)")
        self.assertTrue(nai._parse_detail(medical, URL)["excluded"])
        self.assertTrue(nai._parse_detail(DETAIL, URL.replace("851", "853"))["unverified_address"])
        with patch.object(nai, "_read") as read:
            for url in (URL.replace("-lease/", "/"), URL.replace("nainorcal.com", "nainorcal.com.evil")):
                self.assertTrue(nai.fetch_broker_info(url)["unverified_address"])
            read.assert_not_called()

    def test_no_substitution_for_missing_or_ambiguous_terms(self):
        for html in (DETAIL.replace("1,775 SF, ", ""), DETAIL.replace("1,775 SF", "1,775-2,000 SF"),
                     DETAIL.replace("$2.85", "$2.99", 1), DETAIL.replace("$2.85", "$2.85-3.15")):
            self.assertIsNone(assess_terms(nai._parse_detail(html, URL))["base_monthly"])

    def test_index_failure_and_detail_block_do_not_mean_empty(self):
        with patch.object(nai, "_read", return_value=("<html>login</html>", None)):
            self.assertEqual(nai.search_candidates("San Rafael", "CA", 0, 5000)["status"], "fail")
        denied = nai.listing_access.failure("HTTP 403", blocked=True)
        with patch.object(nai, "_read", side_effect=[(INDEX, None), ("", denied)]) as read:
            result = nai.search_candidates("Sacramento", "CA", 0, 5000)
            self.assertTrue(result["blocked"])
            self.assertEqual(read.call_count, 2)

    def test_city_slug_cannot_override_actual_city(self):
        with patch.object(nai, "_read", side_effect=[(INDEX, None), (DETAIL.replace("San Rafael", "Novato"), None)]):
            self.assertTrue(nai.search_candidates("San Rafael", "CA", 0, 5000)["filtered"])

    def test_index_slices_have_stable_order_and_single_detail(self):
        urls = [URL.replace("851", str(i)) for i in range(100, 107)]
        detail = {"address": "851 Irwin St, San Rafael, CA 94901"}
        with patch.object(nai, "_locations", return_value=(urls[::-1], None)), \
                patch.object(nai, "fetch_broker_info", return_value=detail) as read:
            first = nai.search_candidates("San Rafael", "CA", 0, 5000)
            self.assertEqual(first["page_ids"], urls[:1])
            self.assertEqual(first["total_pages"], 7)
            self.assertFalse(first["last_page"])
            last = nai.search_candidates("San Rafael", "CA", 0, 5000, page=7)
            self.assertEqual(last["page_ids"], urls[6:])
            self.assertTrue(last["last_page"] and last["page_ok"])
            self.assertEqual(read.call_count, 2)

    def test_one_unreadable_detail_does_not_end_the_city_or_commit_its_page(self):
        urls = [URL.replace("851", "100"), URL.replace("851", "101")]
        failed = dict(status="fail", unverified_address=True, message="地址未核实")
        good = dict(address="851 Irwin St, San Rafael, CA 94901")
        with patch.object(nai, "_locations", return_value=(urls, None)), \
                patch.object(nai, "fetch_broker_info", side_effect=[failed, good]):
            first = nai.search_candidates("San Rafael", "CA", 0, 5000)
            self.assertEqual(first["status"], "warn")
            self.assertTrue(first["filtered"] and first["page_ok"])
            self.assertFalse(first["last_page"] or first["empty"])
            self.assertEqual(first["skipped_listing_ids"], urls[:1])
            second = nai.search_candidates("San Rafael", "CA", 0, 5000, page=2)
            self.assertEqual(len(second["candidates"]), 1)
            self.assertTrue(second["last_page"])

    def test_sitemap_and_detail_share_request_gap_and_window(self):
        with patch.object(nai, "_STARTS", deque()), patch.object(nai, "_public_get") as read, \
                patch.object(nai, "time") as clock:
            clock.monotonic.side_effect = [100, 104.9, 105, 300, 700]
            nai._read("/page-sitemap.xml")
            nai._read(URL)
            clock.sleep.assert_called_once()
            self.assertEqual(list(nai._STARTS), [100, 105])
            nai._STARTS.extend(range(110, 280, 5))
            self.assertTrue(nai._read(URL)[1]["retryable"])
            self.assertEqual(read.call_count, 2)
            nai._read(URL)
            self.assertEqual(read.call_count, 3)
