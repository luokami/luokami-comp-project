"""离线检查 OfficeSpace 城市路径、HTTP 状态与首页末页信号。"""
import shutil
import subprocess
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from tests import test_officespace_paging as fixtures
from server.steps import officespace as office


class OfficeSpaceHealthTests(unittest.TestCase):
    def setUp(self):
        fixtures.OfficePagingTests.setUp(self)
        self.enterContext(patch.object(office, "_missing_cache", return_value=None))
    evaluate = fixtures.OfficePagingTests.evaluate

    def first(self, *, total=2, pages=1, more=False, limit=None):
        self.pg.evaluate.side_effect = lambda js: (dict(total=total, maxPage=pages, hasMore=more)
                                                     if js == office._PAGES_JS else self.evaluate(js))
        return office.search_candidates("Los Angeles", "CA", 0, 5000, limit=limit)

    def test_city_segments_and_invalid_input(self):
        self.assertTrue(office._list_url("San José", "CA", 1).endswith("/ca/san-jose"))
        self.assertTrue(office._list_url("La Cañada Flintridge", "CA", 2)
                        .endswith("/ca/la-canada-flintridge?page=2"))
        for city, state in [("", "CA"), ("Hayward", ""), ("Hayward", "California")]:
            self.assertEqual(office.search_candidates(city, state, 0, 5000)["status"], "fail")
        self.navigate.assert_not_called()

    def test_city_404_and_410_are_not_empty_results(self):
        for code in (404, 410):
            self.navigate.return_value = SimpleNamespace(status=code, url="https://example.org/secret")
            result = self.first()
            self.assertEqual(result["http_status"], code)
            self.assertIn("城市入口 /ca/los-angeles", result["message"])
            self.assertNotIn("secret", result["message"])
            self.assertEqual(result["status"], "fail")
            self.assertFalse(result.get("not_found") or result.get("last_page") or result.get("retryable"))
        self.assertEqual(self.navigate.call_count, 2)
        self.pg.evaluate.assert_not_called()

    def test_page_404_not_misreported_as_city_missing_or_end(self):
        next(self.reader)
        self.mode = ""
        self.navigate.return_value = SimpleNamespace(status=404)
        result = next(self.reader)
        self.assertIn("第 2 页", result["message"])
        self.assertNotIn("城市入口", result["message"])
        self.assertEqual(result["status"], "fail")
        self.assertFalse(result.get("not_found"))

    def test_late_404_uses_the_current_page_and_denial_takes_priority(self):
        session = {"seen": set(), "identified": set()}
        first = office.search_candidates("Los Angeles", "CA", 0, 5000, _session=session)
        session["seen"].update(first["page_ids"])
        callback = self.pg.on.call_args.args[1]
        messages = []

        def failed(ms):
            for code in (404, 403, 410):
                callback(SimpleNamespace(status=code, request=SimpleNamespace(is_navigation_request=lambda: True),
                                         frame=self.pg.main_frame))
                messages.append(session["error"]["message"])

        self.pg.wait_for_timeout.side_effect = failed
        result = office.search_candidates("Los Angeles", "CA", 0, 5000, page=2, _session=session)
        self.assertIn("第 2 页", messages[0])
        self.assertTrue(result["blocked"])
        self.assertEqual(result["http_status"], 403)
        self.navigate.assert_called_once()

    def test_soft_404_overrides_stale_cards(self):
        self.body = "Page Not Found"
        result = self.first()
        self.assertEqual(result["status"], "fail")
        self.assertFalse(result["candidates"])
        self.assertNotIn("http_status", result)

    def test_only_exact_city_count_without_forward_signal_confirms_single_page(self):
        self.assertTrue(self.first()["last_page"])
        for kwargs in [dict(total=1), dict(total=3), dict(pages=2), dict(more=True), dict(limit=2)]:
            with self.subTest(**kwargs):
                self.assertFalse(self.first(**kwargs)["last_page"])
        self.current[1]["url"] = self.current[1]["url"].replace("los-angeles", "irvine")
        result = self.first()
        self.assertFalse(result["last_page"])
        self.assertEqual(len(result["candidates"]), 1)

    def test_wrong_first_page_marker_never_confirms_end(self):
        self.marker = 2
        result = self.first()
        self.assertFalse(result.get("last_page") or result.get("candidates"))
        self.assertEqual(result["status"], "fail")

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js")
    def test_count_and_js_only_navigation(self):
        script = "const pages = " + office._PAGES_JS + ";\n" + r"""
const assert = require("node:assert/strict");
const getComputedStyle = () => ({visibility: "visible"});
let controls = [];
const document = {body:{innerText:"2 Results"}, querySelectorAll: s => s.includes("page=") ? [] : controls};
assert.deepEqual(pages(), {maxPage:0, total:2, hasMore:false});
for (const label of ["Load More", "Show more results", "Next Page", "2"]) {
    controls = [{innerText:label, getAttribute:()=>null, getClientRects:()=>[{}],
        matches:()=>false, closest: s=>s.includes("pagination")}];
    assert.equal(pages().hasMore,true);
}
for (const text of ["Showing 1-2 Results", "2 Results of 12", "2 Results\n9 Results"]) {
    document.body.innerText = text;
    assert.equal(pages().total,0);
}
document.body.innerText="Showing 1-2 of 12 Results";
assert.equal(pages().total,12);
"""
        subprocess.run(["node", "-"], input=script, text=True, encoding="utf8", check=True, timeout=10)
