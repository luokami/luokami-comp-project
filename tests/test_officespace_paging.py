"""OfficeSpace 步进翻页回放，不启动浏览器，不向网站发请求。"""
import shutil
import subprocess
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import officespace as office, paginate


def cards(*ids):
    return [{"url": f"https://www.officespace.com/ca/los-angeles/{i}-{i}-main-st",
             "text": f"{i} Main St\n1 Space"} for i in ids]


class OfficePagingTests(unittest.TestCase):
    def setUp(self):
        self.pg = Mock(url=office._list_url("Los Angeles", "CA", 1))
        self.browser = self.enterContext(patch.object(office, "browser"))
        self.browser.new_page_in.return_value = self.pg
        self.browser.stop_requested.return_value = False
        self.browser.shot.return_value = "shot"
        self.navigate = self.enterContext(patch.object(office.listing_access, "open_page", return_value=None))
        self.pg.evaluate.side_effect = self.evaluate
        self.clicks = []
        self.current = cards(101, 102)
        self.pending = []
        self.mode = "next"
        self.marker = 0
        self.body = "0 Results"
        self.reader = office.search_pages("Los Angeles", "CA", 0, 5000)
        self.addCleanup(self.reader.close)

    def evaluate(self, script):
        if script == office._CARDS_JS:
            if self.clicks and self.pending:
                self.current = self.pending.pop(0)
            return self.current
        if script == office._PAGES_JS:
            return {"maxPage": 0, "total": 0}
        if script == office._SCROLL_JS:
            return False
        if script == paginate._MARKER_JS:
            return self.marker
        if script == "() => document.body.innerText":
            return self.body
        if office._ADVANCE_JS in script:
            self.clicks.append(script)
            return self.mode
        raise AssertionError(script)

    def test_click_waits_for_stable_new_results_and_keeps_one_tab(self):
        first = next(self.reader)
        self.assertEqual(first["page_ids"], ["101", "102"])
        self.pending = [cards(101, 102), [], cards(105), cards(106, 107), cards(106, 107)]
        result = next(self.reader)
        self.assertEqual(result["page_ids"], ["106", "107"])
        self.assertIsNone(result["page_ok"])
        self.assertEqual(len(self.clicks), 1)
        self.navigate.assert_called_once()
        self.browser.new_page_in.assert_called_once()
        self.reader.close()
        self.browser.safe_close.assert_called_once_with(self.pg)

    def test_more_appends_only_new_cards_without_inventing_page_marker(self):
        self.marker = 1
        next(self.reader)
        self.mode = "more"
        self.pending = [cards(101, 102, 103)]
        result = next(self.reader)
        self.assertEqual(len(result["candidates"]), 1)
        self.assertIn("103 Main St", result["candidates"][0]["address"])
        self.assertIsNone(result["page_ok"])

    def test_automatic_append_while_queued_does_not_advance_twice(self):
        next(self.reader)
        self.current = cards(101, 102, 103)
        self.assertEqual(len(next(self.reader)["candidates"]), 1)
        self.assertFalse(self.clicks)
        self.navigate.assert_called_once()

    def test_missing_address_can_be_recovered_on_overlapping_page(self):
        missing = {"url": "https://www.officespace.com/ca/los-angeles/101-plaza", "text": "Plaza"}
        self.current = [missing, *cards(102)]
        first = next(self.reader)
        self.assertEqual(first["page_ids"], ["101", "102"])
        self.assertEqual(first["skipped_listing_ids"], ["101"])
        self.assertEqual(first["skipped_count"], 1)
        self.assertFalse(first["last_page"])
        self.assertEqual(len(first["candidates"]), 1)
        self.pending = [[dict(missing, text="101 Main St\n1 Space"), *cards(102, 103)]]
        second = next(self.reader)
        self.assertEqual([office._listing_id(c["listing_url"]) for c in second["candidates"]], ["101", "103"])
        self.assertEqual(second["skipped_count"], 0)

    def test_only_recovered_id_counts_as_progress_and_foreign_ids_are_not_missing(self):
        missing = {"url": "https://www.officespace.com/ca/los-angeles/101-plaza", "text": "Plaza"}
        self.current = [missing, {"url": "https://www.officespace.com/ca/irvine/102-plaza", "text": "Plaza"}]
        first = next(self.reader)
        self.assertEqual(first["skipped_listing_ids"], ["101"])
        self.assertEqual(first["status"], "warn")
        self.pending = [[dict(missing, text="101 Main St\n1 Space")]]
        second = next(self.reader)
        self.assertEqual(second["status"], "pass")
        self.assertEqual(len(second["candidates"]), 1)
        self.assertEqual(second["skipped_count"], 0)

    def test_reordered_stale_response_is_not_a_new_page_or_confirmed_end(self):
        next(self.reader)
        self.pending = [cards(102, 101)]
        result = next(self.reader)
        self.assertEqual(result["status"], "fail")
        self.assertIn("重复", result["message"])
        self.assertFalse(result.get("not_found"))
        self.assertFalse(result.get("candidates"))
        self.navigate.assert_called_once()

    def test_marker_conflict_is_incomplete(self):
        next(self.reader)
        self.marker = 1
        self.pending = [cards(103)]
        result = next(self.reader)
        self.assertEqual(result["status"], "fail")
        self.assertFalse(result.get("not_found"))

    def test_do_not_use_denied_navigation_or_repeat_it(self):
        next(self.reader)
        callback = self.pg.on.call_args.args[1]
        response = Mock(status=403, frame=self.pg.main_frame, headers={})
        response.request.is_navigation_request.return_value = True
        self.pg.wait_for_timeout.side_effect = lambda ms: callback(response)
        result = next(self.reader)
        self.assertTrue(result["blocked"])
        self.assertEqual(result["http_status"], 403)
        self.navigate.assert_called_once()
        self.assertEqual(len(self.clicks), 1)

    def test_external_redirect_rejected(self):
        next(self.reader)
        self.pg.url = "https://www.example.org/ca/los-angeles"
        self.pending = [cards(999)]
        result = next(self.reader)
        self.assertEqual(result["status"], "fail")
        self.assertFalse(result.get("candidates"))
        self.assertFalse(self.clicks)

    def test_cancel_while_scheduled_does_not_click(self):
        next(self.reader)
        self.browser.stop_requested.return_value = True
        self.assertTrue(next(self.reader)["cancelled"])
        self.assertFalse(self.clicks)

    def test_disabled_next_is_end_without_another_request(self):
        next(self.reader)
        self.mode = "end"
        result = next(self.reader)
        self.assertTrue(result["not_found"])
        self.navigate.assert_called_once()

    @unittest.skipUnless(shutil.which("node"), "需要 Node 执行分页 JS")
    def test_only_clicks_same_city_controls_and_prefers_numbered_page(self):
        script = "const advance = " + office._ADVANCE_JS + ";\n" + r"""
const assert = require('node:assert/strict');
const location = new URL("https://www.officespace.com/ca/los-angeles");
const getComputedStyle = () => ({visibility:"visible"});
let elements = [], clicked = [];
const document = {querySelectorAll: () => elements};
function make(text, path, {disabled = false, blocked = false} = {}) {
    return {innerText:text, getClientRects:()=>[{}], getAttribute:()=>null,
        matches:()=>disabled, click:()=>clicked.push(text),
        closest(selector) {
            if (selector === 'a[href]') return new URL(path, location);
            if (selector.startsWith('form,')) return blocked;
            return selector.includes('pagination');
        }};
}
elements = [make("Next","/ca/irvine"),make("Next","https://example.com/ca/los-angeles"),
    make("Next","?page=3",{blocked:true})];
assert.equal(advance(2),"");
elements.push(make("Next","?page=2"),make("2","?page=2"));
assert.equal(advance(2),"next");
assert.deepEqual(clicked,["2"]);
elements = [make("Next","?page=3",{disabled:true})];
assert.equal(advance(3),"end");
assert.deepEqual(clicked,["2"]);
"""
        subprocess.run(["node", "-e", script], check=True, timeout=10)
