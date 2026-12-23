"""Cushman 公开页片段离线回放，无服务、业务库、代理或外网访问。"""
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from server.steps import cushman as cw


def fixture(name):
    return (Path(__file__).parent / "fixtures" / "new_sources_cushman" / f"{name}.html").read_text(encoding="utf8")


class CushmanSourceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(cw.browser, "stop_requested", return_value=False))
        self.enterContext(patch.object(cw.proxy_runtime, "run_connected", side_effect=lambda fn: fn()))
        self.enterContext(patch.object(cw.proxy_runtime, "url", return_value=""))
        self.get = self.enterContext(patch.object(cw.httpx, "get"))
        self.get.side_effect = lambda url, **kw: httpx.Response(
            self.code, text=self.html, request=httpx.Request("GET", url))
        self.code = 200
        self.html = fixture("tempe")
        self.a = cw._US + "properties/for-lease/office/az/tempe/950-w-elliot-road/s225507-255518-l"
        self.q = cw._US + "properties/for-lease/office/az/tempe/1330-w-southern-avenue-100101/s225849s121430391-l"

    def search(self, page=1):
        return cw.search_candidates("Tempe", "AZ", 0, 5000, page=page)

    def test_office_lease_only_and_paging(self):
        result = self.search()
        self.assertEqual(self.get.call_args.args[0], cw._SEARCH + "arizona/city-tempe")
        self.assertEqual([c["listing_url"] for c in result["candidates"]], [self.a, self.q])
        self.assertEqual(result["total_pages"], 2)
        self.assertEqual(result["candidates"][0]["address"], "950 W Elliot Road, Tempe, AZ 85283")
        self.assertFalse(self.search(2)["page_ok"])
        self.assertTrue(self.get.call_args.args[0].endswith("?page=2"))

    def test_wrong_filter_and_incomplete_pagination(self):
        for key in ('"office"', '"tempe"', '"arizona"', '"lease"', "Results 1-3"):
            self.html = fixture("tempe").replace(key, "wrong", 1)
            self.assertEqual(self.search()["status"], "fail", key)

    def test_bad_address_isolated(self):
        self.html = self.html.replace("950 W Elliot Road", "")
        result = self.search()
        self.assertEqual(result["skipped_listing_ids"], ["s225507-255518-l"])
        self.assertEqual([c["listing_url"] for c in result["candidates"]], [self.q])

    def test_multilet_no_future_space_or_inferred_unit(self):
        self.html = fixture("acacia")
        detail = cw.fetch_broker_info(self.a)
        self.assertEqual([r["size"] for r in detail["spaces"]], ["2,437 SF", "2,483 SF"])
        self.assertEqual(detail["spaces"][0]["raw_price"], "$27.50 (Annual)")
        self.assertTrue(all(r["price_uncertain"] and not r["monthly"] for r in detail["spaces"]))
        self.assertEqual(detail["photo_urls"], ["https://assets.cushmanwakefield.com/-/pmedia/255518/p/acacia-court.webp"])

    def test_synthetic_explicit_rate_stays_with_its_own_space(self):
        self.html = fixture("acacia").replace("$27.50 (Annual)", "$12/SF/YR", 2)
        first, second = cw.fetch_broker_info(self.a)["spaces"]
        self.assertEqual(first["monthly"], 2437)
        self.assertIsNone(second["monthly"])

    def test_single_listing_no_fallback_image_or_building_area(self):
        self.html = fixture("quadrum") + '<img src="https://assets.cushmanwakefield.com/-/pmedia/22/p/related.webp">'
        detail = cw.candidates_from_urls([self.q])["candidates"][0]
        self.assertEqual((detail["area"], detail["agent"], detail["phone"]), ("20,618 SF", "Jane Smith", "6025550101"))
        self.assertFalse(detail["photo_urls"])
        self.assertTrue(detail["price_uncertain"])
        self.assertIsNone(detail["spaces"][0]["monthly"])

    def test_disagreeing_contact_not_used(self):
        self.html = fixture("quadrum").replace("tel:+1 602 555 0101", "tel:+1 602 555 0102")
        self.assertFalse(cw.fetch_broker_info(self.q)["phone"])
        self.html = fixture("quadrum").replace(">Jane Smith<", ">Jane Evans<")
        self.assertFalse(cw.fetch_broker_info(self.q)["phone"])

    def test_identity_and_type_are_required(self):
        for before, after in ((self.q, self.a), ("Office", "Retail"), ("For Lease", "For Sublease")):
            self.html = fixture("quadrum").replace(before, after)
            self.assertTrue(cw.fetch_broker_info(self.q)["gone"])
        self.get.reset_mock()
        cw.fetch_broker_info(self.q.replace("www.", "foreign."))
        self.get.assert_not_called()

    def test_access_denied_is_not_an_empty_result(self):
        self.code = 403
        result = cw.candidates_from_urls([self.a, self.q])
        self.assertEqual((result["status"], result["http_status"], result["blocked"]), ("fail", 403, True))
        self.get.assert_called_once()
        self.assertTrue(self.search()["blocked"])
