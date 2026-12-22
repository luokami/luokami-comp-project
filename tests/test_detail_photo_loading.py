"""LoopNet/CityFeet 详情与延迟加载主图。全部使用离线页面数据。"""
import json
import shutil
import subprocess
import unittest
from unittest.mock import Mock, patch

import tests
from server import browser
from server.steps import cityfeet, loopnet


class DetailAvailability(unittest.TestCase):
    address = "17777 Main St, Irvine, CA 92614"
    urls = {loopnet: "https://www.loopnet.com/Listing/17777-Main-St-Irvine-CA/123/",
            cityfeet: "https://www.cityfeet.com/cont/listing/17777-main-st-irvine-ca-92614/cs123"}

    def setUp(self):
        self.page = Mock()
        self.page.title.return_value = self.address
        self.page.goto.return_value.status = 200
        self.enterContext(patch.object(browser, "new_listing_page", return_value=self.page))
        self.enterContext(patch.object(browser, "stop_requested", return_value=False))
        self.enterContext(patch.object(loopnet, "_throttle"))
        self.enterContext(patch.object(loopnet, "_record_block"))

    def test_same_navigation_waits_for_current_document_and_stable_address(self):
        for feed, url in self.urls.items():
            with self.subTest(site=feed.__name__):
                self.page.reset_mock()
                self.page.url = url
                ready = {"body": self.address + "\nOffice for lease"}
                docs = iter([{}, {"body": "Loading"}, {"body": self.address, "loading": True}, ready, ready])
                photos = ["https://images1.loopnet.com/i2/asset1/112/image.jpg"]
                self.page.title.side_effect = [RuntimeError("Execution context was destroyed")] + ["Office"] * 6

                def evaluate(script):
                    if script == feed._DETAIL_JS:
                        return next(docs)
                    return photos if script == loopnet._PHOTO_JS else []

                self.page.evaluate.side_effect = evaluate
                result = feed.fetch_broker_info(url)
                self.assertEqual(result["address"], self.address)
                self.assertEqual(result["photo_urls"], photos)
                self.assertEqual(result["http_status"], 200)
                self.page.goto.assert_called_once()
                self.assertEqual(self.page.goto.call_args.kwargs["wait_until"], "commit")
                self.assertEqual(self.page.wait_for_timeout.call_count, 5)

    def test_missing_address_or_challenge_never_produces_gallery(self):
        for feed, url in self.urls.items():
            for doc, flag in (({}, "retryable"), ({"body": "Checking your browser"}, "blocked"),
                              ({"body": "Access Denied"}, "blocked"),
                              ({"body": f"Nearby Listings\n{self.address}"}, "unverified_address")):
                with self.subTest(site=feed.__name__, data=doc):
                    self.page.reset_mock()
                    self.page.url = url
                    self.page.evaluate.return_value = doc
                    result = feed.fetch_broker_info(url)
                    self.assertTrue(result.get(flag), result)
                    self.assertFalse(result.get("photo_urls"))
                    self.page.goto.assert_called_once()
                    if flag == "blocked":
                        self.page.wait_for_timeout.assert_not_called()

    def test_redirect_while_reading_gallery_discards_every_field(self):
        for feed, url in self.urls.items():
            with self.subTest(site=feed.__name__):
                self.page.url = url

                def evaluate(script):
                    if script == feed._DETAIL_JS:
                        return {"body": self.address + "\n$950/MO"}
                    if script == loopnet._PHOTO_JS:
                        self.page.url = url.replace("123", "124")
                    return ["https://images1.loopnet.com/i2/other/112/image.jpg"]

                self.page.evaluate.side_effect = evaluate
                result = feed.fetch_broker_info(url)
                self.assertTrue(result["unverified_address"])
                self.assertFalse(result.get("photo_urls") or result.get("address") or result.get("price"))


@unittest.skipUnless(shutil.which("node"), "离线 DOM 脚本测试需要 Node.js")
class GallerySelection(unittest.TestCase):
    """用最小 DOM 验证实际 JS 中的选择、排序和 URL 处理，不访问任何页面。"""
    def collect(self, site, images, og=""):
        path = "/cont/listing/17777-main-st/cs123" if site == "cityfeet" else "/Listing/17777-Main-St/123/"
        args = json.dumps({"path": path, "images": images, "og": og})
        js = """
const {path, images, og} = JSON.parse(require("fs").readFileSync(0, "utf8"));
const location = {pathname: path};
const document = {
    title: "17777 Main St, Irvine, CA 92614",
    baseURI: "https://www.loopnet.com/",
    querySelector: () => ({content: og}),
    querySelectorAll: selector => images.filter(img => selector.includes(img.gallery)).map(img => ({
        naturalWidth: 0, alt: "", ...img,
        closest: query => query.startsWith("a[") ? img.link : img.blocked
    }))
};
console.log(JSON.stringify((""" + loopnet._PHOTO_JS + ")()));"
        raw = subprocess.run([shutil.which("node"), "-e", js], input=args, text=True,
                             capture_output=True, check=True, timeout=8)
        page = Mock()
        page.evaluate.return_value = json.loads(raw.stdout)
        return loopnet._photo_urls(page)

    def test_loopnet_regional_image_host_keeps_strict_domain_and_gallery(self):
        url = "https://images.loopnet.co.uk/i2/asset/112/image.jpg"
        urls = [url, url.replace(".uk/", ".uk.example.org/"), url.replace("images.", "ads."),
                url.replace("/i2/", "/elsewhere/")]
        items = [dict(gallery=".primary-carousel-container", src=u,
                      alt="17777 Main St, Irvine, CA for lease - Building Photo") for u in urls]
        self.assertEqual(self.collect("loopnet", items), [url])

    def test_cityfeet_lazy_current_gallery_only(self):
        urls = [f"https://images1.cityfeet.com/i2/asset{i}/110/photo.jpg" for i in range(7)]
        gallery = ".space-carousel"
        items = [dict(gallery=gallery, src=url, alt="More Photos Of 17777 Main St, Irvine")
                 for url in urls]
        items[0].update(naturalWidth=884, alt="Primary Photo Of 17777 Main St, Irvine")
        items[2].update(alt="More Photos Of 123 Main St, Irvine")
        items[3].update(blocked=True)
        items[4].update(link={"pathname": "/cont/listing/unrelated/cs888"})
        items[5].update(gallery=".lister-logo")
        items[6].update(alt="Floor Plan")
        self.assertEqual(self.collect("cityfeet", items), urls[:2])

    def test_loopnet_responsive_building_photos_precede_tours(self):
        a, b, c = [f"https://images1.loopnet.com/i2/asset{i}/117/image.jpg" for i in range(3)]
        large = c.replace("/117/", "/112/")
        images = [dict(gallery=".primary-carousel-slide-img", naturalWidth=359,
                       src=url, alt="17777 Main St, Irvine, CA for lease - " + title)
                  for url, title in ((a, "Building Photo"), (b, "Matterport Community"), (c, "Building Photo"))]
        for scale in ("1200w", "2x"):
            with self.subTest(scale=scale):
                images[2].update(srcset=f"{c} 1x, {large} {scale}, {a} 9x, https://other.org/i2/asset2/x 12x")
                self.assertEqual(self.collect("loopnet", images, a), [a, large, b])

    def test_og_fallback_without_primary_carousel(self):
        url = "https://images1.loopnet.com/i2/primary/112/image.jpg"
        self.assertEqual(self.collect("loopnet", [], url), [url])
        self.assertEqual(self.collect("loopnet", [], "https://example.org/i2/primary/112/image.jpg"), [])
