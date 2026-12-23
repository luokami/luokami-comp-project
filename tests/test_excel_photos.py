import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import load_workbook
from PIL import Image

from server import excel_export
from server.steps import streetview


class ExcelPhotoTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def photo(self, name, index):
        path = self.root / name
        Image.new("RGB", (20, 10), (index, 70, 80)).save(path)
        return str(path)

    def test_cbre_legacy_and_current_views_survive_excel_round_trip(self):
        # 旧版将首图改名移到末尾，原路径失效，其他三个方向仍在原位置。
        missing = str(self.root / "r35_maps_1790000000000.png")
        legacy = [self.photo(name, i) for i, name in enumerate([
            "r35_smarty_1.png", "r35_maps_1790000000001.png",
            "r35_maps_retry_1790000000002.png", "r35_streetview_1790000000003.png",
            "r35_photo_sv0.png", "r35_opencorp_1.png"])]
        error = self.photo("r35_maps_error_1790000000004.png", 30)
        current = [self.photo(name, i + 10) for i, name in enumerate([
            "r36_smarty_1.png", "r36_photo0.png", "r36_photo1.png", "r36_photo2.png",
            "r36_photo_sv_36.8_-121.4_90_abc-X_9_100.png",
            "r36_maps_36.8_-121.4_0_abc-X_9_101.png",
            "r36_maps_36.8_-121.4_180_abc-X_9_102.png",
            "r36_maps_36.8_-121.4_270_abc-X_9_103.png", "r36_opencorp_1.png"])]
        records = [
            dict(id=35, source="cbre", address="A", screenshots=[missing, *legacy, legacy[1], error]),
            dict(id=36, source="crexi", address="B", screenshots=current),
            dict(id=37, source="cbre", address="C",
                 screenshots=[self.photo("r37_maps_1_-2_45_pano_1.png", 21)]),
        ]
        # 旧截图没有逐角度同楼证据，只有明确选中后才应完整导出。
        for record in records:
            record["quality"] = {"street_export": {Path(p).name: True for p in record["screenshots"]
                                 if excel_export.is_street_photo(Path(p).name) and Path(p).is_file()}}
        with patch.object(excel_export, "start_photo_backfill_async") as backfill, \
             patch.object(excel_export.store, "list_records", return_value=[]):
            file = excel_export.export_records(records, out_path=str(self.root / "export.xlsx"))
            backfill.assert_not_called()
        with ZipFile(file) as archive:
            images = [archive.read(n) for n in archive.namelist() if n.startswith("xl/media/")]
            self.assertCountEqual(images, [Path(p).read_bytes() for p in
                                         [*legacy, *current, *records[2]["screenshots"]]])
        wb = load_workbook(file)
        self.addCleanup(wb.close)
        ws = wb.active
        self.assertIn("人工选定", ws["J2"].comment.text)
        self.assertEqual(ws["P1"].value, "房源照片7")
        self.assertEqual(ws["Q1"].value, "查重截图1")
        self.assertEqual(ws["S2"].value, "CBRE")
        anchors = [(im.anchor._from.row + 1, im.anchor._from.col + 1) for im in ws._images]
        self.assertCountEqual(anchors, [(2, c) for c in (9, 10, 11, 12, 13, 17)]
                              + [(3, c) for c in range(9, 18)] + [(4, 10)])

    def test_only_target_angles_export_and_review_never_triggers_backfill(self):
        source = self.photo("r40_photo0.png", 30)
        shots = [self.photo(f"r40_maps_review_1_2_{heading}_abc_1.png", i)
                 for i, heading in enumerate((0, 342, 18))]
        road = self.photo("r41_maps_review_1_2_180_other_1.png", 43)
        with patch.object(streetview, "read_with_recovery", return_value=shots), \
             patch.object(streetview.deepseek_client, "compare_images",
                          return_value={"best_view": 3, "valid_views": [3, 1], "conclusion": "pass"}):
            result = streetview.check_street_view("test", tag="r40", photos=[source])
        self.assertEqual(result["status"], "pass")
        views = [result["screenshot"], *result["extra_shots"]]
        self.assertEqual(views[-1], shots[1])
        self.assertIn("_photo_sv_ok_1_2_18_", views[0])
        self.assertIn("_photo_sv_ok_1_2_0_", views[1])
        copy = self.photo("r40_photo1.png", 30)
        records = [dict(id=40, address="A", screenshots=[source, *views, copy]),
                   dict(id=41, address="B", screenshots=[road])]
        with patch.object(excel_export, "start_photo_backfill_async") as backfill:
            file = excel_export.export_records(records, out_path=str(self.root / "filtered.xlsx"))
            backfill.assert_not_called()
        with ZipFile(file) as archive:
            images = [archive.read(n) for n in archive.namelist() if n.startswith("xl/media/")]
            self.assertCountEqual(images, [Path(p).read_bytes() for p in [source, *views[:2]]])
        self.assertTrue(all(Path(p).is_file() for p in [copy, shots[1], road]))

    def test_manual_street_choices_are_local_to_record_and_survive_area_edit(self):
        from server import store, config
        import run
        self.enterContext(patch.multiple(config, DB_PATH=self.root / "test.db",
                                         DATA_DIR=self.root, SHOTS_DIR=self.root))
        self.enterContext(patch.object(run, "SHOTS", self.root.resolve()))
        store.init_db()
        rid = store.insert_record(dict(address="242 Park Ave", source="cbre", conclusion="待人工"))
        road = f"r{rid}_maps_1234.png"
        target = f"r{rid}_maps_review_1_2_90_id_123.png"
        originals = [self.photo(road, 0), self.photo(target, 1)]
        store.update_record(rid, screenshots=originals, quality={"terms": {"area_sf": 350}})
        self.assertEqual(run.api_records()[0]["street_views"], {road: False, target: False})
        for extra in ("r2_maps_125.png", f"r{rid}_maps_error_123.png", "../test.png"):
            with self.assertRaises(run.HTTPException):
                run.api_street_views(rid, {"choices": {road: False, target: True, extra: True}})
        choices = {road: False, target: True}
        run.api_street_views(rid, {"choices": choices})
        self.assertEqual(store.get_record(rid)["quality"]["terms"]["area_sf"], 350)
        with self.assertRaises(run.HTTPException):
            run.api_street_views(rid, {"choices": {road: True, target: False}})
        run.api_record_update(rid, {"area": "300"})
        record = store.get_record(rid)
        self.assertEqual(record["quality"], {"street_export": choices})
        self.assertEqual(record["conclusion"], "待人工")
        self.assertEqual(run.api_records()[0]["street_views"], choices)
        self.assertEqual(excel_export._image_layout([record])[0][0][1], originals[1:])
        file = excel_export.export_records([record], out_path=str(self.root / "selected.xlsx"))
        with ZipFile(file) as archive:
            self.assertEqual([archive.read(n) for n in archive.namelist() if n.startswith("xl/media/")],
                             [Path(originals[1]).read_bytes()])
        self.assertTrue(all(Path(p).is_file() for p in originals))

    def test_maps_error_is_not_a_photo(self):
        error = self.photo("r35_maps_error_123.png", 9)
        self.assertFalse(excel_export._has_photo({"screenshots": [error]}))
        self.assertEqual(excel_export._classify_shots([error]), ([], [], []))

    def test_area_display_separates_estimates_and_unverified_values(self):
        records = [
            {"area": "2,641", "quality": {"terms": {"area_sf": 2641, "capacity": "1–21"}}},
            {"area": "125"}, {"area": "6 PPL"}, {"area": ""},
            {"area": "300", "quality": {"terms": {"area_sf": 125, "capacity": "1"}}},
            {"area": "1234", "quality": {"terms": {"area_sf": 1234}}},
        ]
        path = excel_export.export_records(records, out_path=str(self.root / "areas.xlsx"))
        wb = load_workbook(path)
        self.addCleanup(wb.close)
        sheet = wb.active
        self.assertEqual([c.value for c in sheet["E"][1:]],
                         [2641, "125（待核）", "6 人（网站估算）", "未取得", "300（待核）", 1234])
        self.assertEqual(sheet["E2"].number_format, '#,##0" SF · 约 1–21 人"')
        self.assertEqual(sheet["E7"].number_format, '#,##0" SF"')
