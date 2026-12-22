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
        main, review, shortage = wb.worksheets
        self.assertEqual(shortage.title, "图片不足")
        self.assertEqual(list(shortage.iter_rows(min_row=2, max_col=5, values_only=True)),
                         [(2, 46, "B", 0, 3)])
        self.assertEqual(shortage["A2"].hyperlink.location, "'核查通过记录'!B3")
        self.assertIn("0/3，缺3张", main["N3"].value)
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
        main, review, shortage = self.export([row]).worksheets
        self.assertEqual(shortage["E2"].value, 2)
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
        main, shortage = self.export([row]).worksheets
        self.assertEqual(self.media, [Path(first).read_bytes(), Path(second).read_bytes()])
        self.assertIn("人工选定", main["K2"].comment.text)
        self.assertIn("重复图已合并 3 张", main["O2"].value)
        self.assertEqual(shortage["E2"].value, 1)

    def test_missing_or_corrupt_files_never_count_as_embedded(self):
        bad = self.root / "r2_maps_review_34_-118_40_abc_300.png"
        bad.write_bytes(b"not a png")
        good = self.image("r2_smarty_123.png", 80)
        row = dict(id=2, conclusion="通过", screenshots=[good, str(bad), str(self.root / "r2_photo0.png")])
        main, review, shortage = self.export([row]).worksheets
        self.assertEqual(shortage["E2"].value, 3)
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
        main, review, _ = self.export([row]).worksheets
        self.assertEqual(len(main._images), 1)
        self.assertEqual(len(review._images), 2)
        self.assertEqual(self.media, [Path(p).read_bytes() for p in (chosen, b, other)])
        self.assertIn("另有 2 张街景未入选", main["N2"].value)
        self.assertIn("重复图已合并 2 张", main["N2"].value)
        row["screenshots"] = [a, chosen]
        main, _ = self.export([row]).worksheets
        self.assertEqual(len(main._images), 1)
        self.assertIsNone(main["N2"].hyperlink)

    def test_exact_three_complete_and_short_rows_preserve_order_and_only_embed_readable_photos(self):
        good = [self.image("r1_photo0.png", 10), self.image("r81_photo1.png", 20),
                self.image("r1_photo_sv_ok_1_2_0_pano_1.png", 30)]
        first = dict(id=1, address="A", conclusion="通过", screenshots=good,
                     quality={"archived_shots": [Path(good[1]).name]})
        bad = self.root / "r2_photo0.png"
        bad.write_bytes(b"not a photo")
        other = [self.image("r2_photo_capture1.png", 55), self.image("r2_access_photo_sv_debug.png", 56)]
        legacy = self.image("r2_maps_2023.png", 50)
        second = dict(id=2, address="B", conclusion="通过",
                      screenshots=[*other, legacy, str(bad), *good])
        self.assertEqual(excel.qualifying_photos(first), good)
        self.assertEqual(excel.qualifying_photos(second), [])
        self.assertFalse(excel._needs_photo(first))
        with patch.object(excel.store, "list_records", side_effect=AssertionError("只读快照")):
            file = excel.export_records([first, second], out_path=str(self.root / "batch.xlsx"),
                                        allow_backfill=False)
        wb = load_workbook(file)
        self.addCleanup(wb.close)
        self.assertEqual(wb.active.max_row, 3)
        self.assertEqual([x.value for x in wb.active["C"][1:]], ["A", "B"])
        self.assertEqual([(p.anchor._from.row, p.anchor._from.col) for p in wb.active._images],
                         [(1, 9), (1, 10), (1, 11), (2, 16), (2, 17)])
        self.assertEqual(wb["图片不足"]["B2"].value, 2)
        self.assertEqual(wb["图片不足"].max_row, 2)
        with ZipFile(file) as book:
            self.assertCountEqual([book.read(p) for p in book.namelist() if p.startswith("xl/media/")],
                                  [Path(p).read_bytes() for p in [*good, *other, legacy]])

    def test_visible_unverified_angles_fill_only_three_without_changing_evidence(self):
        def angle(rid, index, offset):
            path = self.root / f"r{rid}_maps_review_34_-118_{index}_pano_123.png"
            scene = Image.new("RGB", (240, 160), "skyblue")
            ImageDraw.Draw(scene).rectangle((35 + offset, 40, 190, 150), fill="navy")
            scene.save(path)
            return str(path)

        original = self.image("r7_photo0.png", 50)
        rejected = angle(7, 10, 0)
        one, copy, two, extra = angle(7, 20, 3), angle(7, 30, 3), angle(8, 40, 4), angle(7, 50, 5)
        foreign = angle(9, 60, 6)
        choices = {Path(rejected).name: False}
        quality = dict(street_export=choices, archived_shots=[Path(two).name])
        row = dict(id=7, address="A", conclusion="通过", quality=quality,
                   screenshots=[original, rejected, foreign, one, copy, two, extra])
        self.assertEqual(excel.display_photos(dict(row, conclusion="核查中")), [original, one, two])
        self.assertEqual(excel.qualifying_photos(row), [original])
        self.assertFalse(excel._needs_photo(dict(row, listing_url="https://www.crexi.com/example")))
        main, review, shortage = self.export([row]).worksheets
        self.assertEqual([main[p].value for p in ("K2", "L2")], ["待核实", "待核实"])
        self.assertIn("展示已齐", main["P2"].value)
        self.assertEqual(len(main._images), 3)
        self.assertEqual(len(review._images), 1)
        self.assertEqual([shortage.cell(2, n).value for n in (4, 5, 7, 8, 9, 10)],
                         [1, 2, 3, 0, 2, "展示已齐，核实不足"])
        self.assertCountEqual(self.media, [Path(p).read_bytes() for p in (original, one, two, extra)])
        self.assertEqual(quality["street_export"], {Path(rejected).name: False})
        row["screenshots"] = [one, copy, two, extra]
        main, shortage = self.export([row]).worksheets
        self.assertEqual([main[p].value for p in ("J2", "K2", "L2")], ["待核实"] * 3)
        self.assertEqual([shortage.cell(2, n).value for n in (4, 7, 8)], [0, 3, 0])

    def test_black_blank_corrupt_or_diagnostic_views_cannot_satisfy_display_minimum(self):
        paths = []
        for n, color in enumerate(("black", "white", "grey")):
            path = self.root / f"r5_maps_review_1_2_{n}_pano_10.png"
            Image.new("RGB", (240, 160), color).save(path)
            paths.append(str(path))
        bad = self.root / "r5_maps_review_1_2_10_pano_10.png"
        bad.write_bytes(b"truncated")
        paths.append(str(bad))
        for name in ("maps_error_1", "photo_sv_debug", "smarty", "opencorp"):
            path = self.root / f"r5_{name}.png"
            Image.effect_noise((240, 160), 55).save(path)
            paths.append(str(path))
        self.assertEqual(excel.display_photos(dict(id=5, conclusion="通过", screenshots=paths)), [])

    def test_match_requires_bound_verified_view_id_and_cannot_override_exclusion(self):
        paths = [self.image(f"r3_maps_review_1_2_{i}_pano_1.png", i) for i in (1, 2)]
        detail = dict(matched_views=[1, 2], view_files={"1": paths[0], "2": paths[1]}, best_view=1)
        v = dict(address="A", listing_url="source", street=dict(status="pass", detail=detail))
        row = dict(id=3, address="A", listing_url="source", conclusion="通过", screenshots=paths,
                   quality=dict(verification=v, street_export={Path(paths[1]).name: False}))
        self.assertEqual(excel.qualifying_photos(row), paths[:1])
        self.assertEqual(excel.qualifying_photos(dict(row, address="B")), [])
        self.assertEqual(excel.qualifying_photos(dict(row, listing_url="other")), [])
        detail["matched_views"] = []
        self.assertEqual(excel.qualifying_photos(row), [])
        del detail["matched_views"]
        self.assertEqual(excel.qualifying_photos(row), [])

    def test_active_collection_deferred_even_when_two_photos_exist(self):
        row = dict(id=3, address="A", conclusion="通过", screenshots=[
            self.image(f"r3_photo{i}.png", i) for i in (1, 2)])
        self.assertTrue(excel._needs_photo(row))
        with patch.object(excel, "_collection_running", return_value=True), patch.object(excel, "_bprint"):
            wb = self.export([row])
        self.assertIn("补图已暂缓", wb["图片不足"]["F2"].value)

    def test_backfill_retains_existing_originals_avoids_duplicate_saves_and_paid_rechecks(self):
        from server.steps import streetview
        imgs = [self.image(f"r3_photo{i}.png", i) for i in (1, 2, 3)]
        duplicate = self.image("r3_photo4.png", 1)
        row = dict(id=3, address="A", conclusion="通过", source="crexi", listing_url="url", screenshots=imgs[:2])
        with patch.object(streetview, "grab_listing_photos", return_value=[duplicate, imgs[2]]) as grab, \
                patch.object(streetview, "check_street_view", return_value={"status": "pass"}) as check:
            self.assertEqual(excel._backfill_one(row, "streetview"), imgs[2:])
            check.assert_not_called()
            grab.return_value = [duplicate]
            row["screenshots"].append(str(self.root / "r3_maps_review_1_2_0_a_1.png"))
            self.assertEqual(excel._backfill_one(row, "streetview"), [])
            check.assert_not_called()
            row["screenshots"].pop()
            self.assertEqual(excel._backfill_one(row, "streetview"), [])
            self.assertEqual(check.call_args.kwargs["photos"], imgs[:2])
            grab.reset_mock()
            row.update(source="cbre", listing_url="https://cbre.com/a")
            excel._backfill_one(row, "streetview")
            grab.assert_not_called()

    def test_source_denial_stops_same_batch_without_contacting_another_listing(self):
        from server.pipeline import FEEDS
        from server.source_reads import SourceReads
        from server.source_recovery import SourceRecovery
        from server.shared_pacing import SharedPacing
        with patch.object(FEEDS["crexi"][0], "fetch_broker_info", return_value={"http_status": 403}) as fetch:
            recovery = SourceRecovery(delays=(), scheduler=SourceReads(pacing=SharedPacing(self.root)))
            for suffix in ("1", "2"):
                reasons = []
                info = excel._paced_detail(f"https://www.crexi.com/{suffix}", recovery, reasons)
                self.assertTrue(info["blocked"])
                self.assertEqual(reasons, ["来源受限，本轮停用"])
            fetch.assert_called_once()

    def test_ordinary_background_only_uses_the_source_and_attempts_each_id_once(self):
        from server.steps import streetview
        row = dict(id=9, address="A", conclusion="通过", source="crexi", listing_url="url",
                   screenshots=[self.image("r9_photo1.png", 1)])
        with patch.object(excel.store, "get_record", return_value=row), \
                patch.object(excel.store, "save_photo_backfill") as save, \
                patch.object(streetview, "grab_listing_photos", return_value=[]) as grab, \
                patch.object(streetview, "check_street_view") as check, \
                patch.object(excel.browser, "close_current"), patch.object(excel.browser, "set_worker_ns"), \
                patch.object(excel, "_bprint"), patch.dict(excel._BACKFILL_STATE, stop=False):
            excel._backfill_parallel([row, row])
            self.assertEqual(excel.backfill_status()["results"][0]["count"], 1)
            grab.assert_called_once()
            save.assert_not_called()
            check.assert_not_called()
            row["quality"] = {"verification": {"street": {"detail": {"view_files": {"1": "old"}}}}}
            excel._backfill_parallel([row], allow_streetview=True)
            check.assert_not_called()
