"""离线重放 CommercialCafe 搜索摘要、分页控件和过期页码。"""
import json
import shutil
import subprocess
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import commercialcafe as cafe


def page(n):
    return cafe._list_url("Los Angeles", "CA", n, price_max=5000)


class CafePageCount(unittest.TestCase):
    def test_summary_excludes_unrelated_counts(self):
        text = ("Los Angeles, CA Office Spaces for Rent\n"
                "Discover the best office spaces for rent in Los Angeles, CA among 530 for rent listings, "
                "which average an asking price of $51.93 per square foot.\n"
                "Related searches\n2,670 listings\nCalifornia 21,200 properties")
        self.assertEqual(cafe._page_hint({}, text, page(7), 7), (18, "summary", 0, 0))
        self.assertEqual(cafe._page_hint({}, "2,670 listings", page(7), 7), (0, "unknown", 0, 0))

    def test_range_must_match_current_page(self):
        text = "Showing 31–60 of 285 properties\namong 530 for rent listings"
        self.assertEqual(cafe._page_hint({}, text, page(2), 2), (10, "range", 0, 0))
        for wrong in ("1-30 of 285", "31-45 of 300", "31-60 of 14", "31-60 of 285\n31-60 of 311"):
            self.assertEqual(cafe._page_hint({}, wrong, page(2), 2), (0, "unknown", 0, 0))
        self.assertEqual(cafe._page_hint({}, "among 28 for rent listings", page(1), 1)[0], 0)

    def test_links_must_keep_origin_city_filters_and_page_case(self):
        good = page(10)
        for url in (good.replace(".com/", ".com.example.org/"), good.replace("5000", "1000"),
                    good.replace("los-angeles", "another-city"), good.replace("Page=", "page="),
                    good + "&Page=2", good.split("?")[0] + "?Page=10"):
            self.assertEqual(cafe._page_link(url, page(2)), 0, url)
        self.assertEqual(cafe._page_link(good.replace("listingType=lease&PropertyType=Office", "PropertyType=Office&listingType=lease"),
                                         page(2)), 10)

    def test_only_last_control_is_strong_evidence(self):
        meta = {"links": [{"url": page(9)}, {"url": page(10)}]}
        self.assertEqual(cafe._page_hint(meta, "", page(2), 2), (0, "unknown", 0, 10))
        meta["links"][1]["last"] = True
        self.assertEqual(cafe._page_hint(meta, "1,500 listings", page(2), 2), (10, "last", 10, 10))
        meta["links"].append({"url": page(11), "last": True})
        self.assertEqual(cafe._page_hint(meta, "", page(2), 2), (0, "unknown", 0, 11))

    def read(self, meta, body="2,670 listings"):
        pg = Mock(url=page(3))
        def evaluate(script):
            if script == cafe._CAFE_PAGES_JS:
                return meta
            if script == cafe._CARDS_JS:
                return [{"url": "https://www.commercialcafe.com/commercial-property/us/ca/example/",
                         "text": "Example\n123 Main St, Los Angeles, CA"}]
            return body
        pg.evaluate.side_effect = evaluate
        with patch.object(cafe, "browser") as browser, patch.object(cafe, "_wait_challenge"), \
                patch.object(cafe.listing_access, "open_page", return_value=None):
            browser.new_page_in.return_value = pg
            return cafe.search_candidates("Los Angeles", "CA", 0, 5000, page=3)

    def test_metadata_and_unconfirmed_redirect(self):
        links = [{"url": page(10), "last": True}]
        result = self.read({"current": 3, "links": links})
        self.assertTrue(result["page_ok"])
        self.assertFalse(result["page_estimate"])
        self.assertEqual((result["page_visible_max"], result["page_confirmed_last"]), (10, 10))
        for marker in (1, 2, 5):
            with self.subTest(marker=marker):
                wrong = self.read({"current": marker, "links": links})
                self.assertTrue(wrong["retryable"])
                self.assertFalse(wrong.get("not_found"))

    def test_first_page_alone_does_not_prove_end(self):
        for links, body in (
            ([], "1-30 of 60"),
            ([{"url": page(2).replace("5000", "1000"), "last": True}], "1-30 of 60"),
            ([{"url": page(2)}], "2,670 listings"),
            ([{"url": page(2)}], "1–30 of 530 listings"),
            ([{"url": page(2), "last": True}], "1–30 of 530 listings"),
            ([{"url": page(2), "last": True}], "among 530 for rent listings"),
            ([{"url": page(2), "last": True}], "1–30 of 60\n1–30 of 71"),
        ):
            with self.subTest(links=links, body=body):
                result = self.read({"current": 1, "links": links}, body)
                self.assertTrue(result["retryable"])
                self.assertFalse(result.get("not_found"))
                self.assertEqual(result["total_pages"], 0)

    def test_first_page_with_consistent_end(self):
        for link, body in (({"url": page(2), "last": True}, ""), ({"url": page(2)}, "1-30 of 59 listings")):
            result = self.read({"current": 1, "links": [link]}, body)
            self.assertTrue(result["not_found"])
            self.assertFalse(result["page_ok"])
            self.assertEqual(result["total_pages"], 2)

    @unittest.skipUnless(shutil.which("node"), "Node unavailable")
    def test_visible_controls_only(self):
        code = """
        const getComputedStyle = el => ({visibility: el.hidden ? 'hidden' : 'visible'});
        const el = props => ({getClientRects:()=>[{}], closest:()=>null, relList:{contains:()=>false}, ...props});
        const pager = el({querySelectorAll: sel => sel === 'a[href]'
            ? [el({href:'p10', ariaLabel:'Last Page'}), el({href:'p999', hidden:true})]
            : [el({innerText:'3'}), el({innerText:'999', hidden:true})]});
        const document = {querySelectorAll:()=>[pager]};
        """
        code += "console.log(JSON.stringify((" + cafe._CAFE_PAGES_JS + ")()));"
        out = subprocess.check_output(["node", "-e", code], timeout=10, text=True)
        self.assertEqual(json.loads(out), {"current": 3, "links": [{"url": "p10", "last": True}]})
