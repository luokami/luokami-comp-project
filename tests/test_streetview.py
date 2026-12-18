import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from server import deepseek_client as ai, excel_export, shot_paths
from server.steps import streetview as sv


class StreetViewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def file(self, name):
        p = self.root / name
        p.write_bytes(b"\x89PNG\r\n\x1a\n")
        return str(p)

    def test_repair_only_missing_renamed_view(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE records (id INTEGER, screenshots TEXT)")
        display = self.file("r35_photo_sv0.png")
        ts = int(Path(display).stat().st_mtime * 1000)
        missing = str(self.root / f"r35_maps_{ts}.png")
        other = self.file(f"r35_maps_{ts+1}.png")
        old = str(self.root / f"r35_maps_{ts-90000}.png")
        db.execute("INSERT INTO records VALUES (35, ?)", (json.dumps([old, missing, other, display]),))
        self.assertEqual(shot_paths.repair_renamed_views(db, self.root), 1)
        self.assertEqual(shot_paths.repair_renamed_views(db, self.root), 0)
        self.assertEqual(json.loads(db.execute("SELECT screenshots FROM records").fetchone()[0]),
                         [old, display, other])

    def test_recheck_never_compares_street_view_with_itself(self):
        photo = self.file("r35_photo0.jpg")
        views = [self.file(n) for n in ("r35_photo_sv0.png", "r35_photo_sv_1_2_90_id_1.png",
                                       "r35_photo_sv_imp0.png", "r36_photo0.jpg")]
        self.assertEqual(shot_paths.listing_photos(35, views + [photo]), [photo])

    def test_actual_panorama_and_north(self):
        url = "https://www.google.com/maps/@36.85,-121.4,89a,90y,96t/data=!1sabc_9!2e0!6s"
        self.assertEqual(sv._panorama(url), (36.85, -121.4, 0, "abc_9"))
        self.assertIsNone(sv._panorama(url.replace("!2e0", "!2e10")))
        self.assertIsNone(sv._panorama(url.replace("36.85,-121.4", "0,0")))
        self.assertIn("Stevens", sv._strip_unit("123 Stevens St #5"))

    def test_fallback_stays_near_target_heading(self):
        page, headings = Mock(), []

        def navigate(page, url, **kwargs):
            q = parse_qs(urlsplit(url).query)
            self.assertEqual(q["pano"], ["pano_id"])
            h = int(q["heading"][0])
            headings.append(h)
            page.url = f"/@1,2,89a,90y,{h}h,96t/data=!1spano_id!2e0!6s"

        with patch.multiple(sv, _open_address_view=Mock(return_value=(1, 2, 268.6, "pano_id")),
                            _google_throttle=Mock(), _goto_retry=navigate, _google_blocked=Mock(return_value=False),
                            shot=lambda page, tag: tag, _crop_clean=lambda s: s,
                            _usable_street_image=lambda s: True):
            self.assertEqual(len(sv._capture_street_views(page, "address", "r35")), 3)
        self.assertEqual(headings, [269, 251, 287])

    def test_best_view_used_once_in_review_and_export(self):
        for with_source in (True, False):
            with self.subTest(with_source=with_source):
                shots = [self.file(f"r35_maps_review_1_2_{i}_test_{int(with_source)}.png") for i in (0, 90)]
                photos = [self.file("r35_photo0.jpg")] if with_source else []
                with patch.object(sv, "read_with_recovery", return_value=shots), \
                     patch.object(ai, "compare_images", return_value={"best_view": 2, "conclusion": "pass"}), \
                     patch.object(ai, "pick_best_streetviews", return_value=[2]):
                    res = sv.check_street_view("address", tag="r35", photos=photos)
                main = res["screenshot"]
                self.assertIn("_photo_sv_ok_1_2_90_", main)
                self.assertEqual(res["photos"], photos)
                paths = [main, *res["extra_shots"], *res["photos"]]
                self.assertTrue(all(Path(p).exists() for p in paths))
                self.assertEqual(excel_export._classify_shots(paths)[1], [main, *photos])
                self.assertEqual(res["extra_shots"], [shots[0]])

    def test_backfill_keeps_other_directions_after_selection(self):
        shots = [self.file(f"r35_maps_review_1_2_{i}_pano_1.png") for i in (0, 90, 180, 270)]
        with patch.object(sv, "_read_maps", return_value=shots.copy()), \
             patch.object(ai, "pick_best_streetviews", return_value=[3, 1, 4]):
            paths = sv.grab_streetview_as_photo("address", "r35")
        self.assertEqual(paths, [shots[i].replace("_maps_review_", "_photo_sv_ok_") for i in (2, 0, 3)])
        self.assertEqual(excel_export._classify_shots(paths)[1], paths)

    def test_unusable_views_cannot_pass(self):
        with patch.object(ai.config, "DEEPSEEK_API_KEY", "test"), \
                patch.object(ai, "_chat_content", return_value='{"conclusion":"pass","best_view":1}'):
            path = self.file("r35_photo0.jpg")
            self.assertEqual(ai.compare_images(["missing", path], [path])["conclusion"], "suspect")
            with self.assertRaises(ValueError):
                ai.compare_images([path], ["missing"])
        with patch.object(sv, "read_with_recovery", return_value=[path]), \
                patch.object(ai, "pick_best_streetviews", return_value=[]):
            self.assertEqual(sv.check_street_view("address")["status"], "suspect")
