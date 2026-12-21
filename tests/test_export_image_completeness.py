"""离线验证 Excel 图片归属、人工选图、待复核页及可见缺图说明。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import tests
from openpyxl import load_workbook
from PIL import Image, ImageDraw
from server import excel_export as excel


class ImageCompletenessTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.backfill = self.enterContext(patch.object(excel, "start_photo_backfill_async",
                                                       side_effect=AssertionError("禁止补查")))
        self.enterContext(patch.object(excel.store, "list_records", return_value=[]))

    def image(self, name, index):
        path = self.root / name
        Image.new("RGB", (42, 28), (index, 20, 40)).save(path)
        return str(path)

    def export(self, rows):
        path = excel.export_records(rows, out_path=str(self.root / "out.xlsx"))
        self.backfill.assert_not_called()
        with ZipFile(path) as book:
            self.media = [book.read(p) for p in book.namelist() if p.startswith("xl/media/")]
        wb = load_workbook(path)
        self.addCleanup(wb.close)
        return wb

    def test_passed_row_without_selected_view_keeps_originals_on_separate_sheet(self):
        smarty = self.image("r46_smarty_100.png", 10)
        oc = self.image("r46_opencorp_200.png", 20)
        views = [self.image(f"r46_maps_review_34_-118_{n}_abc_300.png", n) for n in (30, 40, 50)]
        first = dict(id=45, conclusion="不通过", address="A", screenshots=[
            self.image("r45_maps_review_34_-118_60_def_400.png", 60)])
        record = dict(id=46, conclusion="通过", address="B", screenshots=[smarty, *views, oc, views[0]])
        wb = self.export([first, record])
        main, review = wb.worksheets
        self.assertEqual(main.max_row, 3)
        self.assertEqual([(p.anchor._from.row, p.anchor._from.col) for p in main._images], [(2, 8), (2, 10)])
        self.assertIn("3 张待复核", main["J3"].value)
        self.assertIn("主表 2 张", main["N3"].value)
        self.assertEqual(main["N3"].hyperlink.location, "'待复核街景'!A2")
        self.assertIsNone(main["N3"].hyperlink.target)
        self.assertEqual(review.title, "待复核街景")
        self.assertIn("不能作为通过依据", review["E1"].value)
        self.assertEqual(list(review.iter_rows(min_row=2, max_col=4, values_only=True)),
                         [(2, 46, "B", n) for n in (1, 2, 3)])
        self.assertEqual(len(review._images), 3)
        self.assertCountEqual(self.media, [Path(p).read_bytes() for p in [smarty, oc, *views]])
        self.assertEqual(record["conclusion"], "通过")

    def test_no_rejected_foreign_or_error_image_in_either_sheet(self):
        accepted, rejected, pending = [
            self.image(f"r2_maps_review_34_-118_{n}_abc_300.png", n) for n in (10, 20, 30)]
        foreign = self.image("r1_maps_review_34_-118_10_xyz_100.png", 40)
        error = self.image("r2_maps_error_123.png", 50)
        choices = {Path(accepted).name: True, Path(rejected).name: False}
        row = dict(id=2, conclusion="通过", address="A", quality={"street_export": choices},
                   screenshots=[accepted, rejected, pending, error, foreign], step4="pass：查重通过（同址缓存）")
        main, review = self.export([row]).worksheets
        self.assertEqual(len(main._images), 1)
        self.assertEqual(len(review._images), 1)
        self.assertIn("人工选定", main["J2"].comment.text)
        for item in ("人工排除 1 张", "非本记录", "无效地图截图", "查重使用同址缓存"):
            self.assertIn(item, main["N2"].value)
        self.assertCountEqual(self.media, [Path(p).read_bytes() for p in (accepted, pending)])

    def test_selected_street_angles_survive_while_pixel_copies_and_listing_thumbnails_merge(self):
        # 两个同机位视角的画面重叠，入口处的标识在第二张中有变化。
        front = Image.new("RGB", (480, 320), "skyblue")
        facade = ImageDraw.Draw(front)
        facade.rectangle((20, 60, 430, 310), fill="tan")
        facade.rectangle((170, 160, 240, 310), fill="navy")
        entrance = front.copy()
        ImageDraw.Draw(entrance).rectangle((186, 170, 204, 174), fill="white")
        paths = []
        for kind, heading, image in (("photo_sv_ok", 297, front), ("maps_review", 279, entrance),
                                     ("photo_sv_ok", 315, front)):
            path = self.root / f"r7_{kind}_34_-118_{heading}_{'z' * 22}_100.png"
            image.save(path)
            paths.append(str(path))
        first, second, copy = paths
        thumbnail, large = self.root / "r7_photo0.png", self.root / "r7_photo1.png"
        front.resize((240, 160)).save(thumbnail)
        front.save(large)
        row = dict(id=7, conclusion="通过", screenshots=[first, str(thumbnail), str(large), second, copy],
                   quality={"street_export": {Path(second).name: True}})
        main, = self.export([row]).worksheets
        self.assertEqual(self.media, [Path(first).read_bytes(), large.read_bytes(), Path(second).read_bytes()])
        self.assertIn("人工选定", main["L2"].comment.text)
        self.assertIn("重复图已合并 2 张", main["P2"].value)

    def test_missing_or_corrupt_files_never_count_as_embedded(self):
        bad = self.root / "r2_maps_review_34_-118_40_abc_300.png"
        bad.write_bytes(b"not a png")
        good = self.image("r2_smarty_123.png", 80)
        row = dict(id=2, conclusion="通过", screenshots=[good, str(bad), str(self.root / "r2_photo0.png")])
        main, review = self.export([row]).worksheets
        self.assertEqual(self.media, [Path(good).read_bytes()])
        self.assertEqual(review["E2"].value, "截图加载失败")
        for text in ("主表 1 张", "文件缺失 1 张", "图片加载失败 1 张"):
            self.assertIn(text, main["N2"].value)
        self.assertNotIn("另有", main["N2"].value)

    def test_review_drops_only_pixel_copies_of_main_or_other_candidates(self):
        pano = "z" * 22
        chosen = self.image(f"r9_photo_sv_ok_34_-118_297_{pano}_10.png", 20)
        a, b, duplicate, other = [
            self.image(f"r9_maps_review_34_-118_{heading}_{pano}_{index}.png", color)
            for index, (heading, color) in enumerate(((297, 20), (279, 21), (279, 21), (315, 22)))]
        row = dict(id=9, conclusion="通过", screenshots=[a, b, chosen, duplicate, other])
        main, review = self.export([row]).worksheets
        self.assertEqual(len(main._images), 1)
        self.assertEqual(len(review._images), 2)
        self.assertEqual(self.media, [Path(p).read_bytes() for p in (chosen, b, other)])
        self.assertIn("另有 2 张街景未入选", main["N2"].value)
        self.assertIn("重复图已合并 2 张", main["N2"].value)
        row["screenshots"] = [a, chosen]
        main, = self.export([row]).worksheets
        self.assertEqual(len(main._images), 1)
        self.assertIsNone(main["N2"].hyperlink)
