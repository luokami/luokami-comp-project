"""邮箱中间池页签。只向离线浏览器提供本地静态页面和合成数据。"""
from pathlib import Path
from unittest import TestCase, skipUnless
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


STATIC = Path(__file__).resolve().parents[1] / "static"
INDEX = STATIC / "index.html"
EDGE = Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")


@skipUnless(EDGE.is_file(), "需要 Edge")
class InlinePoolTests(TestCase):
    def test_tab_keeps_page_and_pauses_hidden_polling(self):
        calls = []

        def route(req):
            path = urlsplit(req.request.url).path
            calls.append((req.request.method, path))
            if path in ("/", "/email-pool"):
                page = INDEX if path == "/" else STATIC / "email-pool.html"
                return req.fulfill(content_type="text/html", body=page.read_bytes())
            if path == "/api/email-pool/settings":
                return req.fulfill(json=dict(enabled=False, mode="knowledge_only", base_url=""))
            if path == "/api/email-pool":
                return req.fulfill(json=dict(counts={}, items=[], filtered_total=0))
            return req.fulfill(json={})

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=str(EDGE), headless=True)
            try:
                context = browser.new_context(offline=True, service_workers="block")
                context.route("**/*", route)
                page = context.new_page()
                page.set_default_timeout(5000)
                page.goto("https://pool.test/")
                self.assertNotIn(("GET", "/email-pool"), calls)
                page.locator("#priceMax").fill("4789")
                page.locator('[data-page="email-pool"]').click()
                panel = page.frame_locator("#emailPoolFrame")
                panel.locator("#pageInfo:not(:empty)").wait_for()
                self.assertEqual(page.url, "https://pool.test/")
                self.assertFalse(panel.locator('a[href="/"]').is_visible())
                panel.locator("#base").fill("https://draft.test")
                panel.locator("#filter").select_option("submitted")
                page.wait_for_function("""() => {
                    const frame=document.getElementById('emailPoolFrame');
                    return frame.offsetHeight >= frame.contentDocument.querySelector('main').offsetHeight;
                }""")
                page.locator('[data-page="new"]').click()
                self.assertEqual(page.locator("#priceMax").input_value(), "4789")
                inner = page.frame(url="https://pool.test/email-pool")
                inner.wait_for_function("() => pollTimer === undefined", polling=50)
                self.assertEqual(page.url, "https://pool.test/")
                page.locator('[data-page="email-pool"]').click()
                inner.wait_for_function("() => pollTimer !== undefined")
                self.assertEqual(panel.locator("#base").input_value(), "https://draft.test")
                self.assertEqual(panel.locator("#filter").input_value(), "submitted")
                self.assertEqual(calls.count(("GET", "/email-pool")), 1)
                self.assertTrue(all(m == "GET" for m, p in calls if p.startswith("/api/email-pool")))
                page.goto("https://pool.test/email-pool")
                self.assertTrue(page.locator('a[href="/"]').is_visible())
            finally:
                browser.close()
