"""使用临时项目、临时库验证换目录、并发补图和物理 ID 重排。"""
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

from PIL import Image

import tests
from server import browser, config, excel_export as excel, shot_paths, store, task_evidence
from server.steps import streetview


class DevicePhotoTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.old = self.root / "安装 A" / "data" / "screenshots"
        self.shots = self.root / "设备 乙" / "data" / "screenshots"
        self.old.mkdir(parents=True)
        self.shots.mkdir(parents=True)
        self.enterContext(patch.multiple(
            config, DATA_DIR=self.shots.parent, SHOTS_DIR=self.shots, DB_PATH=self.shots.parent / "test.db"))
        store.init_db()

    def photo(self, name, color="red", *, old=False):
        path = (self.old if old else self.shots) / name
        Image.new("RGB", (420, 265), color).save(path)
        return str(path)

    def record(self, number, paths=()):
        return store.insert_record(dict(address=f"{number} Main Street, Irvine, CA 92614", source="crexi",
                                        listing_url=f"https://www.crexi.com/{number}", screenshots=list(paths)))

    def test_moved_database_keeps_manual_selection_and_local_bytes(self):
        import run
        name, approved, review = ("r1_photo0.jpg", "r1_photo_sv_ok_1_2_35_id_1.png",
                                  "r1_maps_review_1_2_55_id_2.png")
        old = [self.photo(n, old=True) for n in (name, approved, review)]
        rid = self.record(101, old)
        self.assertEqual(rid, 1)
        local = [self.photo(n, c) for n, c in zip((name, approved, review), ("green", "blue", "yellow"))]
        record = store.get_record(rid)
        self.assertEqual(record["screenshots"], local)
        with patch.object(run, "SHOTS", self.shots.resolve()):
            run.api_street_views(rid, {"choices": {approved: False, review: True}})
        dest = self.shots.parent / "新目录.xlsx"
        excel.export_records([store.get_record(rid)], out_path=str(dest))
        with ZipFile(dest) as z:
            self.assertCountEqual([z.read(n) for n in z.namelist() if n.startswith("xl/media/")],
                                  [Path(local[0]).read_bytes(), Path(local[2]).read_bytes()])
        self.assertFalse(any(Path(p).parent == self.old for p in store.get_record(rid)["screenshots"]))

    def test_unsafe_paths_never_open_old_volume_or_another_record(self):
        path = self.photo("r1_photo1.jpg")
        paths = [str(self.old / "r2_photo1.jpg"), self.photo("r2_photo1.jpg"),
                 str(self.root / "untrusted" / "r1_photo1.jpg"), str(self.shots / ".." / "r1_photo2.jpg"),
                 r"\\server\share\data\screenshots\r1_photo1.jpg",
                 r"G:\test\data\screenshots\r1_photo1.jpg", "r1_photo1.jpg", None]
        self.assertEqual(shot_paths.local_shots(1, paths, self.shots), [path])
        link = self.shots / "r1_photo42.jpg"
        with patch.object(Path, "is_symlink", return_value=True):
            self.assertEqual(shot_paths.local_shots(1, [str(link)], self.shots), [])

    def test_delete_reindexes_without_losing_original_or_writing_old_job(self):
        first = self.record(100)
        old_task = store.get_record(first)
        image = self.photo("r2_photo0.jpg")
        self.record(200, [image])
        self.record(300)
        self.assertTrue(store.delete_record(first))
        self.assertFalse(store.save_photo_backfill(old_task, [self.photo("r1_photo9.jpg")]))
        row = store.get_record(first)
        self.assertTrue(row["address"].startswith("200 "))
        self.assertEqual(row["screenshots"], [image])
        self.assertEqual(list(map(Path, task_evidence.record_view(row)["photos"])), [Path(image)])
        self.assertEqual(shot_paths.listing_photos(1, [image], row["quality"]["archived_shots"]), [image])
        store.update_record(first, quality={}, area="25")
        self.assertEqual(store.get_record(first)["screenshots"], [image])
        self.assertEqual(store.get_record(2)["screenshots"], [])

    def test_changed_photos_or_address_cancel_pending_write(self):
        rid = self.record(101)
        before = store.get_record(rid)
        path = self.photo("r1_photo3.jpg")
        store.update_record(rid, address="105 Main Street")
        self.assertFalse(store.save_photo_backfill(before, [path]))
        current = store.get_record(rid)
        self.assertTrue(store.save_photo_backfill(current, [path]))
        self.assertFalse(store.save_photo_backfill(current, [self.photo("r1_photo4.jpg")]))
        self.assertEqual(store.get_record(rid)["screenshots"], [path])

    def test_missing_old_image_and_reused_id_do_not_share_file(self):
        self.record(100)
        self.record(200, [str(self.old / "r2_photo0.jpg")])
        store.delete_record(1)
        self.assertEqual(self.record(300), 2)
        data = io.BytesIO()
        Image.new("RGB", (400, 350), "blue").save(data, "JPEG")
        with patch.object(streetview, "_is_shared_photo", return_value=False):
            new = streetview._save_photo(data.getvalue(), "r2", 0)
        store.update_record(2, screenshots=[new])
        self.assertTrue(excel._needs_photo(store.get_record(1)))
        self.assertEqual(store.get_record(2)["screenshots"], [new])
        self.assertNotIn(new, store.get_record(1)["screenshots"])

    def test_export_does_not_refresh_a_recycled_physical_id(self):
        self.record(100)
        stale = store.get_record(1)
        self.record(200, [self.photo("r2_photo8.jpg")])
        store.delete_record(1)
        dest = self.shots.parent / "旧任务.xlsx"
        with patch.object(excel, "start_photo_backfill_async") as start:
            excel.export_records([stale], out_path=str(dest))
            start.assert_not_called()
        with ZipFile(dest) as archive:
            self.assertFalse([p for p in archive.namelist() if p.startswith("xl/media/")])

    def test_cold_start_checks_network_before_background_only(self):
        with patch.object(excel.proxy_runtime, "check_once", return_value=False) as ready, \
                patch.object(excel, "_backfill_parallel") as work, patch.object(excel, "_bprint"), \
                patch.dict(excel._BACKFILL_STATE, running=True):
            excel._backfill_worker([{"id": 1}])
            work.assert_not_called()
            self.assertFalse(excel._BACKFILL_STATE["running"])
            ready.return_value = True
            excel._backfill_worker([{"id": 1}])
            work.assert_called_once()
            self.assertEqual(ready.call_count, 2)

    def test_unicode_windows_profile_inspection(self):
        d = str(self.root / "中文 测试")
        proc = Mock(stdout=f'78|chrome "--user-data-dir={d}" --no-first-run {browser._BACKGROUND_WINDOW_ARGUMENT}\n')
        with patch.object(browser, "_profile_registry", {d}), \
                patch.object(browser.subprocess, "CREATE_NO_WINDOW", 0, create=True), \
                patch.object(browser.subprocess, "run", return_value=proc) as call:
            self.assertEqual(browser._all_profile_pids(), {d: {78}})
            self.assertEqual(call.call_args.kwargs["encoding"], "utf-8")
            self.assertIn("OutputEncoding", call.call_args.args[0][-1])
