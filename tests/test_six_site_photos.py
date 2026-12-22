"""六站公开实测发现的相册、室外镜头、识图判定边界。离线运行。"""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image
from playwright.sync_api import TimeoutError as PlaywrightTimeout

import tests
from server import config, deepseek_client as ai, excel_export as excel
from server.photo_quality import dedupe_photos
from server.steps import commercialcafe as cafe, streetview as sv


class SixSitePhotos(unittest.TestCase):
    def test_current_gallery_only(self):
        page = Mock()
        url = "https://cdn.commercialsearch.com/images/site/19.jpg"
        page.evaluate.return_value = [
            url, url + "?height=88", url.replace("19", "no_property_photo_3"), url,
            url.replace(".com/", ".com.external.test/"), "https://images.test/profile.jpg"]
        self.assertEqual(cafe._property_images(page), [url])

    def test_grouped_address(self):
        self.assertTrue(cafe._shared_gallery("675 Anton Blvd, CA", "Plaza - 655 & 675 Anton Blvd"))
        self.assertTrue(cafe._shared_gallery("940 South Coast Drive", "940 and 950 South Coast Drive"))
        self.assertTrue(cafe._shared_gallery("675 Anton Blvd", "Pacific Arts Plaza - 655 - 675 Anton Boulevard"))
        for title in ("3200 Bristol - 3200 Bristol Street", "655 & 675 Main St", "675 - 678 SF"):
            self.assertFalse(cafe._shared_gallery("675 Anton Boulevard", title))

    def test_redirect_during_gallery_read(self):
        page = Mock()
        page.url = url = "https://www.commercialcafe.com/listing/current/"
        page.title.return_value = "123 Main St"
        page.evaluate.return_value = {"body": "For Lease", "contacts": []}
        def images(pg):
            pg.url = url + "other/"
            return ["https://cdn.commercialcafe.com/images/a/22.jpg"]
        with patch.object(cafe.browser, "new_page_in", return_value=page), \
                patch.object(cafe.browser, "goto_retry", return_value=None), \
                patch.object(cafe.browser, "safe_close"), patch.object(cafe, "_wait_challenge"), \
                patch.object(cafe, "_property_images", side_effect=images):
            res = cafe.fetch_broker_info(url, parse_detail=lambda data: {"address": "123 Main St"})
        self.assertTrue(res.get("gone"))
        self.assertFalse(res.get("address") or res.get("photo_urls"))

    def test_no_generic_fallback_no_unrelated_origin(self):
        address = "100 Main St, Irvine, CA 92614"
        url = "https://www.commercialcafe.com/listing/one/"
        with patch.object(cafe, "fetch_broker_info") as feed, patch.object(sv, "download_photo_urls") as download, \
                patch.object(sv, "stop_requested", return_value=False):
            for changes in ({"shared_gallery": True}, {"address": "200 Main St, Irvine, CA 92614"},
                            {"photo_urls": []}, {"blocked": True}, {"gone": True}, {"is_campus": True}):
                feed.return_value = {"address": address, "photo_urls": ["pic"], **changes}
                self.assertEqual(sv.grab_listing_photos(url, "r9", address=address), [])
            download.assert_not_called()
            feed.reset_mock()
            for invalid in ("https://www.cbre.com/a", "https://www.commercialcafe.com.bad.test/",
                            "http://www.commercialcafe.com/a", "https://bad@www.commercialcafe.com/"):
                self.assertEqual(sv.grab_listing_photos(invalid, "r9"), [])
            feed.assert_not_called()
            feed.return_value = {"address": address, "photo_urls": ["pic"]}
            download.return_value = ["original"]
            self.assertEqual(sv.grab_listing_photos(url, "r9", address=address), ["original"])
            download.assert_called_once()

    def test_no_origin_retains_review_without_charging_or_reopening(self):
        with patch.object(sv, "read_with_recovery", return_value=["r9_maps_review_1.png"]) as read, \
                patch.object(ai, "pick_best_streetviews") as pick, patch.object(ai, "compare_images") as compare:
            res = sv.check_street_view("100 Main", "https://www.loopnet.com/a", photos=[])
        self.assertEqual(res["status"], "suspect")
        self.assertIn("_maps_review_", res["screenshot"])
        read.assert_called_once()
        pick.assert_not_called()
        compare.assert_not_called()

    def test_no_duplicate_charge_or_automatic_export_for_missing_image(self):
        with patch.object(sv, "grab_listing_photos", return_value=["original.jpg"]), \
                patch.object(sv, "check_street_view", side_effect=RuntimeError) as check, \
                patch.object(excel, "_bprint"):
            record = dict(source="officespace", id=5, listing_url="https://www.officespace.com/x",
                          address="100 Main Street")
            self.assertEqual(excel._backfill_one(record, "streetview"), ["original.jpg"])
            self.assertEqual(check.call_args.kwargs["photos"], ["original.jpg"])
            self.assertTrue(check.call_args.kwargs["require_original"])

    def test_curb_retains_original_pin_and_rejects_remote_geocode(self):
        pg = Mock()
        pg.url = "/place/office/data=!3d35.0002!4d-118.0"
        pg.locator.return_value.first.wait_for.side_effect = PlaywrightTimeout("no preview")
        near = Mock(return_value=(35, -118, 180, "abc"))
        geo = Mock(return_value=(35, -118))
        with patch.multiple(sv, _google_throttle=Mock(), _goto_retry=Mock(), _view_near=near,
                            _google_blocked=Mock(return_value=False), stop_requested=lambda: False, _geocode=geo):
            self.assertEqual(sv._open_address_view(pg, "office"),
                             (35, -118, 0, "abc", (35.0002, -118)))
            near.assert_called_once_with(pg, geo.return_value)
            near.reset_mock()
            geo.return_value = (36, -117)
            sv._open_address_view(pg, "office")
            near.assert_called_once_with(pg, (35.0002, -118))
            near.reset_mock()
            sv._google_blocked.return_value = True
            self.assertIsNone(sv._open_address_view(pg, "office"))
            near.assert_not_called()

    def test_camera_zoom_and_adjacent_views(self):
        self.assertEqual(sv._camera_fov((35, -118), None), 90)
        self.assertEqual(sv._camera_fov((35, -118), (35.0001, -118)), 90)
        self.assertLess(sv._camera_fov((35, -118), (35.0008, -118)), 70)
        self.assertEqual(sv._camera_fov((35, -118), (35.0015, -118)), 48)

    def test_duplicate_pan_requires_overlapping_image(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pano = "z" * 22
        def save(heading, image, pid=pano):
            path = folder / f"r77_maps_review_35_-118_{heading}_{pid}_12345678.png"
            image.save(path)
            return str(path)
        img = Image.effect_noise((540, 340), 85).convert("RGB")
        corner = save(342, img)
        entry = save(18, Image.effect_noise((540, 340), 85))
        self.assertEqual(len(dedupe_photos([corner, entry], collapse_pans=True)), 2)
        first = save(359, img)
        second = save(0, img)
        self.assertEqual(dedupe_photos([first, second], collapse_pans=True), [first])
        side = save(1, Image.effect_noise((540, 340), 85), "y" * 22)
        self.assertEqual(len(dedupe_photos([side, first], collapse_pans=True)), 2)

    def test_source_copy_never_overwrites_history_and_rejects_bad_content(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.object(config, "SHOTS_DIR", root), patch.object(sv, "_is_shared_photo", return_value=False):
            old = root / "r1_photo0.png"
            old.write_bytes(b"history")
            buf = io.BytesIO()
            Image.new("RGB", (640, 480)).save(buf, "PNG")
            new = Path(sv._save_photo(buf.getvalue(), "r1", 0))
            self.assertNotEqual(old, new)
            self.assertEqual(old.read_bytes(), b"history")
            self.assertEqual(new.read_bytes(), buf.getvalue())
            self.assertIsNone(sv._save_photo(buf.getvalue()[:55], "r1", 1))
            small = io.BytesIO()
            Image.new("RGB", (175, 175)).save(small, "PNG")
            self.assertIsNone(sv._save_photo(small.getvalue(), "r1", 2))


class BuildingEvidence(unittest.TestCase):
    def test_basic_correspondence_does_not_require_two_features(self):
        self.assertEqual(self.answer(matched_features=["窗带"])["conclusion"], "pass")

    def answer(self, *, shared=False, **overrides):
        data = dict(conclusion="pass", visible_number="123", source_exteriors=[1],
                    source_checks=[dict(photo=1, scene="facade", subject="三层玻璃楼")],
                    matched_features=["竖向石柱", "三角玻璃门廊"], key_differences=[],
                    view_checks=[dict(view=i, scene="facade", source=[1], number="123", feature="三角门廊")
                                 for i in (1, 2, 3)], best_view=1, valid_views=[1, 2, 3])
        data.update(overrides)
        with patch.object(ai.config, "DEEPSEEK_API_KEY", "offline"), \
                patch.object(ai, "_comparison_photo", return_value="test"), \
                patch.object(ai, "_chat_content", return_value=json.dumps(data)) as chat:
            r = ai.compare_images(["1", "2", "3"], ["a"], "123 Main St", shared_gallery=shared)
            chat.assert_called_once()
            self.assertTrue(chat.call_args.kwargs["street_selection"])
            prompt = chat.call_args.args[0][0]["text"]
            self.assertEqual("123 Main St" in prompt, not shared)
            return r

    def test_incomplete_or_conflicting_original(self):
        for patch_data in (dict(source_exteriors=[]), dict(source_exteriors=[2]),
                           dict(source_checks=None), dict(source_numbers=[124]),
                           dict(visible_number=999), dict(matched_features=[]),
                           dict(source_checks=[dict(photo=1, scene="context", subject="招牌后方邻店")])):
            with self.subTest(data=patch_data):
                self.assertEqual(self.answer(**patch_data)["conclusion"], "suspect")
        self.assertEqual(self.answer()["valid_views"], [1, 2, 3])

    def test_per_view_rules(self):
        one = dict(view=1, source=[1], scene="facade", feature="一个可见拱门", number="123",
                   plate_location="画面中间的拱门上方")
        for bad in ({"scene": "wall"}, {"scene": "road"}, {"number": "99"}, {"source": [2]},
                    {"source": []}, {"feature": ""}, {"view": True}, {"view": 5}):
            checks = [{**one, **bad}, {**one, "view": 2}]
            self.assertEqual(self.answer(view_checks=checks)["valid_views"], [2])
        self.assertFalse(self.answer(view_checks=[one, one])["valid_views"])
        self.assertFalse(self.answer(view_checks=[])["valid_views"])
        self.assertFalse(self.answer(shared=True, visible_number="")["valid_views"])
        self.assertFalse(self.answer(shared=True, view_checks=[{**one, "number": ""}])["valid_views"])
        self.assertFalse(self.answer(shared=True, view_checks=[{**one, "plate_location": "123"}])["valid_views"])
        self.assertEqual(self.answer(shared=True, view_checks=[one])["valid_views"], [1])

    def test_repeated_evidence_from_one_original_needs_review(self):
        checks = [dict(view=i, scene="facade", source=[1], number="", feature="喷泉前庭和入口")
                  for i in (1, 2)]
        checks[1]["feature"] = "喷泉前庭 和入口"
        result = self.answer(visible_number="", view_checks=checks)
        self.assertEqual(result["conclusion"], "suspect")
        self.assertEqual(result["valid_views"], [])
        checks[1]["feature"] = "西侧立面连续石柱与拱形入口"
        self.assertEqual(self.answer(visible_number="", view_checks=checks)["valid_views"], [1, 2])

    def test_shared_gallery_copied_plate_evidence_is_not_independent(self):
        checks = [dict(view=i, scene="facade", source=[1], number="123",
                       feature="入口左方门廊上可见123", plate_location="左侧门廊上部") for i in (1, 2, 3)]
        result = self.answer(shared=True, view_checks=checks)
        self.assertEqual(result["conclusion"], "suspect")
        self.assertFalse(result["valid_views"])
        checks[2]["feature"] = "右侧墙面中部，玻璃门上方123"
        self.assertEqual(self.answer(shared=True, view_checks=checks)["valid_views"], [3])
        checks[0]["feature"] = "正面视角石柱之间的门廊上方123"
        checks[1]["number"] = ""
        self.assertEqual(self.answer(shared=True, view_checks=checks)["valid_views"], [1, 3])

    def test_shared_gallery_conflicting_lead_number_needs_review(self):
        checks = [dict(view=1, scene="facade", source=[1], number="125",
                       feature="左侧入口石柱", plate_location="石柱顶端"),
                  dict(view=2, scene="facade", source=[1], number="123",
                       feature="正面玻璃门", plate_location="玻璃门上方")]
        result = self.answer(shared=True, visible_number="125", view_checks=checks)
        self.assertEqual(result["conclusion"], "suspect")
        self.assertFalse(result["valid_views"])

    def test_reject_needs_target_number_on_actual_facade(self):
        data = dict(conclusion="reject", best_view=0, valid_views=[], key_differences=["层数矛盾"])
        check = dict(view=1, scene="facade", feature="三层混凝土建筑", number="123")
        self.assertEqual(self.answer(**data, view_checks=[check])["conclusion"], "reject")
        for changes in (dict(visible_number=""), dict(shared=True), dict(view_checks=[]),
                        dict(view_checks=[check, check]), dict(view_checks=[{**check, "view": 4}]),
                        dict(view_checks=[{**check, "scene": "road"}]),
                        dict(view_checks=[{**check, "number": "124"}])):
            self.assertEqual(self.answer(**data, **changes)["conclusion"], "suspect")

    def test_office_filter_does_not_reject_for_unexplained_label(self):
        with patch.object(ai.config, "DEEPSEEK_API_KEY", "offline"), \
                patch.object(ai, "_comparison_photo", return_value="photo"), \
                patch.object(ai, "_chat_content", return_value='{"conclusion":"not_office"}'):
            self.assertEqual(ai.check_office_photos(["test"])["conclusion"], "uncertain")
