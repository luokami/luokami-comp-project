from unittest import TestCase, skipUnless
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright
from tests.test_inline_pool import INDEX, EDGE


@skipUnless(EDGE.is_file(), "需要 Edge")
class ManualBrowser(TestCase):
    def test_select(self):
        self.check_decision(False)

    def test_reject(self):
        self.check_decision(True)

    def check_decision(self, reject):
        shots = [f"r123_maps_review_34_-118_{i}_pano_123.png" for i in (1,2)]
        row = dict(id=123, address="123 Sample", conclusion="不通过", created_at="2026-01-01",
                   step3="suspect：AI 判定=suspect", review_reason="ai", screenshots=shots,
                   street_review_revision="version", street_views=dict.fromkeys(shots,False))
        received = []
        if reject:
            row.update(street_can_reject=True,street_review_blocker="用途待核实",screenshots=[],street_views={})
        def route(req):
            path = urlsplit(req.request.url).path
            if path == "/":
                return req.fulfill(content_type="text/html",body=INDEX.read_bytes())
            if path.endswith("reject-street"):
                received.append(req.request.post_data_json)
                return req.fulfill(json=dict(ok=True))
            if path.endswith("approve-street"):
                received.append(req.request.post_data_json)
                if len(received)==1:
                    return req.fulfill(status=422,json=dict(detail="合格图不足"))
                return req.fulfill(json=dict(ok=True))
            if path.endswith("/rejected"):
                return req.fulfill(json=[row])
            if path.endswith("/123"):
                return req.fulfill(json=row)
            return req.fulfill(json=[] if path=="/api/records" else {})
        with sync_playwright() as pw:
            with pw.chromium.launch(executable_path=str(EDGE),headless=True) as browser:
                context = browser.new_context(offline=True,service_workers="block")
                context.route("**/*", route)
                page = context.new_page()
                page.set_default_timeout(4500)
                page.goto("http://offline.test/")
                page.locator('.tab[data-page=records]').click()
                page.locator('#recordsHeading').click(click_count=3)
                page.locator('[data-suspect]').click()
                button = page.locator('#manualStreetPass')
                button.wait_for()
                self.assertTrue(button.is_disabled())
                if reject:
                    deny = page.locator("#manualStreetReject")
                    page.once("dialog",lambda dialog:dialog.dismiss())
                    deny.click()
                    self.assertFalse(received)
                    page.once("dialog",lambda dialog:dialog.accept())
                    deny.click()
                    page.locator("#suspectInfo").filter(has_text="已确认不通过").wait_for()
                    self.assertEqual(received,[dict(confirmed=True,revision="version")])
                    self.assertEqual(page.locator("[data-suspect]").count(),0)
                    return
                boxes = page.locator('[data-confirm-street]')
                boxes.last.check()
                self.assertTrue(button.is_disabled())
                page.locator("#confirmOfficeUse").check()
                self.assertTrue(button.is_disabled())
                page.locator("#confirmNoShop").check()
                button.click()
                page.get_by_text("合格图不足").wait_for()
                self.assertEqual(received,[dict(confirmed=True,revision="version",views=shots[1:],
                                                independent_office=True,no_storefront=True)])
                boxes.first.check()
                button.click()
                page.locator("#suspectInfo").filter(has_text="已复核通过").wait_for()
                self.assertEqual(received[-1]["views"],shots)
                self.assertEqual(page.locator("[data-suspect]").count(),0)
