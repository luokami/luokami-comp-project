"""离线构造同批地址的典型页面结构，不含真实响应或网络请求。"""
import unittest
from unittest.mock import patch

from server.source_progress import detail_issue
from server.steps import loopnet


class LoopNetReadyTests(unittest.TestCase):
    address = "1750 N Vermont Ave, Los Angeles, CA 90027"
    url = "https://www.loopnet.com/Listing/1750-N-Vermont-Ave/1234/"

    def setUp(self):
        self.browser = self.enterContext(patch.object(loopnet, "browser"))
        self.browser.stop_requested.return_value = False
        self.browser.goto_retry.return_value.status = 200
        self.pg = self.browser.new_listing_page.return_value
        self.pg.url = self.url
        self.pg.title.return_value = self.address + " | LoopNet"
        self.enterContext(patch.object(loopnet, "_throttle"))
        self.enterContext(patch.object(loopnet, "_record_block"))
        self.enterContext(patch.object(loopnet, "supplement_phone"))
        self.gallery = self.enterContext(patch.object(loopnet, "_photo_urls", return_value=[]))
        self.enterContext(patch.object(loopnet.loaded_photos, "expect"))

    def read(self, snapshot):
        self.frames = 0
        def evaluate(script):
            if script == loopnet._DETAIL_JS:
                self.frames += 1
                return snapshot(self.frames)
            return []
        self.pg.evaluate.side_effect = evaluate
        return loopnet.fetch_broker_info(self.url)

    def test_split_addresses_and_headings(self):
        cases = [
            ("932 Wilson St\nLos Angeles, CA", "932 Wilson St, Los Angeles, CA"),
            ("6535 – 6547 Santa Monica Blvd\nLos Angeles\nCA", "6535-6547 Santa Monica Blvd, Los Angeles, CA"),
            ("Office | 3679 Motor Ave, Los Angeles, CA", "3679 Motor Ave, Los Angeles, CA"),
            ("1750 N Vermont Ave\nLos Angeles, CA\n90027", self.address),
            ("1750 N Vermont Ave Los Angeles, CA 90027", self.address),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(loopnet.parse_detail_text(text)["address"], expected)

    def test_dynamic_body_stable_terms(self):
        def snapshot(n):
            rent = 900 if n == 1 else 950
            return {"body": self.address + "\n$" + str(rent) + f"/MO\nViews {n}\nNearby Properties\n932 Wilson St, Los Angeles, CA"}
        result = self.read(snapshot)
        self.assertEqual(result["address"], self.address)
        self.assertIn("950", result["raw_price"])
        self.assertEqual(self.frames, 3)
        self.browser.goto_retry.assert_called_once()
        self.gallery.assert_called_once()

    def test_units_survive_heading_separators_and_bare_title(self):
        for text in ("1750 N Vermont Ave - Suite 100, Los Angeles, CA 90027",
                     self.address + " - Suite 100", self.address + " | Ste 100"):
            with self.subTest(text=text):
                result = self.read(lambda n: {"body": text + "\nOffice for lease"})
                self.assertEqual(loopnet.unit_key(result["address"]), "100")
                self.assertFalse(result["address_conflict"])
        conflict = loopnet.parse_detail_text(self.address + " | Ste 102", title=self.address + " - Suite 101")
        self.assertTrue(conflict["address_conflict"])
        self.assertFalse(conflict["address"])

    def test_loading_marker_or_empty_table_waits_for_price(self):
        for pending in ("Loading leasing information...", "1 Space Available"):
            with self.subTest(pending=pending):
                def snapshot(n):
                    terms = pending if n < 3 else "$1000/MO"
                    return {"body": f"{self.address}\n{terms}\nViews {n}"}
                result = self.read(snapshot)
                self.assertEqual(self.frames, 4)
                self.assertIn("1000", result["raw_price"])

    def test_visible_dom_heading_after_navigation(self):
        body = "Navigation\n" * 40 + self.address + "\nOffice for lease"
        result = self.read(lambda n: {"body": body, "headings": [self.address]})
        self.assertEqual(result["address"], self.address)
        self.assertEqual(self.frames, 2)

    def test_reject_conflicts(self):
        for doc in ({"body": self.address, "identity_conflict": True},
                    {"body": self.address.replace("90027", "90028")},
                    {"body": "932 Wilson St\nFor Lease\n" + self.address, "headings": ["932 Wilson St"]},
                    {"body": self.address + "\n932 Wilson St, Los Angeles, CA"}):
            with self.subTest(doc=doc):
                result = self.read(lambda n: doc)
                self.assertEqual(detail_issue(result), "详情页挂牌或地址冲突，未采用")
                self.assertFalse(result.get("retryable"))
                self.gallery.assert_not_called()

    def test_timeout_causes_never_leak_unverified_fields(self):
        for reason, snapshot in [
            ("正文未加载", lambda n: {"body": self.address, "loading": True}),
            ("地址解析失败", lambda n: {"body": "Office\n$950/MO", "headings": [self.address]}),
            ("关键字段未稳定", lambda n: {"body": self.address + f"\n${900+n}/MO"}),
        ]:
            with self.subTest(reason=reason):
                result = self.read(snapshot)
                self.assertTrue(result["retryable"])
                self.assertEqual(detail_issue(result), f"详情页正文或地址未就绪（{reason}）")
                self.assertFalse(result.get("address") or result.get("price"))
                self.gallery.assert_not_called()

    def test_challenge_preempts_stable_address(self):
        result = self.read(lambda n: {"body": self.address if n == 1 else "Checking your browser"})
        self.assertTrue(result["blocked"])
        self.assertEqual(self.frames, 2)
        self.gallery.assert_not_called()

    def test_deadline_reason(self):
        for suffix in ("待重试", "保留为待重试"):
            info = {"message": f"详情补抓超过时间预算，{suffix}", "unverified_address": True}
            self.assertEqual(detail_issue(info), "详情补抓超过时间预算")
