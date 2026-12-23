"""两套界面共用同一个任务与记录页面。拦截全部请求，只使用临时浏览器上下文。"""
from unittest import TestCase, skipUnless
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from tests.test_inline_pool import EDGE, INDEX, STATIC


@skipUnless(EDGE.is_file(), "需要 Edge")
class LayoutSwitchTests(TestCase):
    def setUp(self):
        self.calls = []
        self.status = {"task_running": False}
        pw = self.enterContext(sync_playwright())
        browser = self.enterContext(pw.chromium.launch(executable_path=str(EDGE), headless=True))
        context = browser.new_context(offline=True, service_workers="block",
                                      viewport={"width": 1440, "height": 960})
        context.route("**/*", self.route)
        context.add_init_script("""
            window.streams = [];
            window.EventSource = class extends EventTarget {
                constructor(url) { super(); this.url = url; streams.push(this); }
                close() { this.closed = true; }
            };
        """)
        self.page = context.new_page()
        self.page.set_default_timeout(5500)
        self.find = self.page.locator

    def route(self, route):
        path = urlsplit(route.request.url).path
        self.calls.append((route.request.method, path))
        files = {
            "/": (INDEX, "text/html; charset=utf-8"),
            "/static/layout-switch.js": (STATIC / "layout-switch.js", "text/javascript; charset=utf-8"),
            "/static/layout-switch.css": (STATIC / "layout-switch.css", "text/css; charset=utf-8"),
        }
        if path in files:
            file, mime = files[path]
            return route.fulfill(content_type=mime, body=file.read_bytes())
        if path == "/api/status":
            return route.fulfill(json=self.status)
        if path == "/api/sources":
            return route.fulfill(json={"sources": [{"key": "cimls"}, {"key": "nai"}]})
        if path == "/api/records/street-suspects/rejected":
            return route.fulfill(json=[dict(id=123, address="123 Sample", source="cbre",
                                            conclusion="不通过", review_reason="ai",
                                            step3="suspect：AI 判定=suspect")])
        if path in ("/api/records", "/api/records/dates"):
            return route.fulfill(json=[])
        return route.fulfill(json={})

    def test_five_clicks_only(self):
        self.page.goto("https://layout.test/")
        self.assertEqual(self.find("#useSidebar,#useClassic").count(),0)
        title = self.find(".hero h1")
        title.click(click_count=4)
        self.assertTrue(title.is_visible())
        self.find("#priceMin").click()
        title.click()
        self.assertTrue(title.is_visible())
        self.page.wait_for_timeout(2300)
        title.click(click_count=4)
        self.assertTrue(title.is_visible())
        title.click()
        self.find("#sideFold").click()
        self.find(".sideBrand svg").click(click_count=4)
        self.assertTrue(self.find("body.sidebar").count())
        self.find(".sideBrand svg").click()
        title.wait_for()
        self.assertTrue(all(method=="GET" for method,_ in self.calls))

    def test_switch_preserves_form_and_preference(self):
        self.page.goto("https://layout.test/")
        self.find(".hero h1").wait_for()
        self.assertFalse(self.find("body.sidebar").count())
        self.find("#state").select_option("CA")
        self.find("#city").select_option("San Diego")
        self.find("#priceMax").fill("3890")
        self.find('.srcChk[value="nai"]').check()
        self.find('.srcChk[value="crexi"]').uncheck()
        self.find(".hero h1").click(click_count=5)
        self.find("body.sidebar").wait_for()
        self.find("#sideFold").click()
        self.find("#sideFold").click()
        self.page.set_viewport_size({"width": 1110, "height": 880})
        self.assertEqual(self.find("#srcGroup label:visible").count(), 9)
        self.assertTrue(self.find("#srcGroup label:visible").evaluate_all("""labels => labels.every(l => {
            const r = document.createRange();
            r.selectNodeContents(l.lastChild);
            return r.getClientRects().length === 1 && l.scrollWidth <= l.clientWidth + 1;
        })"""))
        self.page.set_viewport_size({"width": 1440, "height": 960})
        self.find(".sideBrand").click(click_count=5)
        self.find("body:not(.sidebar)").wait_for()
        self.assertEqual(self.find("#priceMax").input_value(), "3890")
        self.assertEqual(self.find("#city").input_value(), "San Diego")
        self.assertTrue(self.find('.srcChk[value="nai"]').is_checked())
        self.assertFalse(self.find('.srcChk[value="crexi"]').is_checked())
        self.assertEqual(self.calls.count(("GET", "/")), 1)
        self.find(".hero h1").click(click_count=5)
        self.page.reload()
        self.find("body.sidebar").wait_for()
        self.find(".sideBrand").click(click_count=5)
        self.page.reload()
        self.find(".hero h1").wait_for()
        self.assertFalse(self.find("body.sidebar").count())

    def test_triple_heading_both_layouts(self):
        self.page.goto("https://layout.test/")
        for mode in ("classic", "sidebar"):
            if mode == "sidebar":
                self.find(".hero h1").click(click_count=5)
                self.find("body.sidebar").wait_for()
            self.find('.tab[data-page="records"]').click()
            self.find("#recordsHeading").click(click_count=2)
            self.assertFalse(self.find("#streetSuspects").is_visible())
            self.find("#recordsHeading").click()
            self.find("#streetSuspects [data-suspect]").wait_for()
            self.find("#suspectBack").click()
            self.find("#recordsHeading").wait_for()
        self.assertEqual(self.calls.count(("GET", "/api/records/street-suspects/rejected")), 2)

    def test_running_task_survives_layout_switch(self):
        self.status.update(task_running=True, task_id="offline-session", workers_n=2,
                           city="San Diego", state="CA", target=8, processed=4, approved=2)
        self.page.goto("https://layout.test/")
        self.page.wait_for_function("() => streams.length === 1")
        self.find("#stopBtn").wait_for()
        self.find(".hero h1").click(click_count=5)
        self.find('.tab[data-page="progress"]').click()
        self.find("#page-progress #progressCard").wait_for()
        self.find("#stopBtn").wait_for()
        self.page.evaluate("""() => streams[0].onmessage({data:JSON.stringify({
            time:"12:00",level:"info",message:"offline-log-marker"
        })})""")
        self.assertIn("offline-log-marker", self.find("#log").text_content())
        self.find(".sideBrand").click(click_count=5)
        self.find("#page-new #progressCard").wait_for()
        self.find("#stopBtn").wait_for()
        self.assertTrue(self.find("#startBtn").is_disabled())
        self.assertIn("offline-log-marker", self.find("#log").text_content())
        self.assertEqual(self.page.evaluate("streams.map(s => [s.url, !!s.closed])"),
                         [["/api/tasks/offline-session/events", False]])
        self.assertEqual(self.calls.count(("GET", "/")), 1)
        self.assertTrue(all(method == "GET" for method, _ in self.calls), self.calls)
