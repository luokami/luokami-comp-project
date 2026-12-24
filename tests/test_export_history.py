from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import tests
from PIL import Image
from openpyxl import load_workbook
from server import config, excel_export as excel, export_history as history
from scripts.import_export_history import exported_rows


class ExportHistoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(config, "DATA_DIR", self.root))
        pic = self.root / "r1_photo0.png"
        Image.new("RGB", (50, 40), "blue").save(pic)
        self.row = dict(id=1, created_at="2026-12-23T10:00:00",
                        address="123 Main St Ste 101, Austin, TX 78701", conclusion="通过",
                        screenshots=[str(pic)], source="cbre", quality={})
        self.out = self.root / "out.xlsx"

    def save(self, rows, **kwargs):
        return excel.export_records(rows, out_path=str(self.out), allow_backfill=False, **kwargs)

    def test_duplicates_keep_latest_with_pictures_and_preserve_other_suites(self):
        older = dict(self.row, id=2, created_at="2026-12-22")
        newer = dict(self.row, id=3, created_at="2026-12-24", screenshots=[])
        other = dict(self.row, id=4, address=self.row["address"].replace("101", "102"),
                     quality=dict(archived_shots=[Path(self.row["screenshots"][0]).name]))
        older["quality"] = other["quality"]
        stats = {}
        self.save([older, self.row, other, newer], export_stats=stats)
        self.assertEqual(stats["exported"], 2)
        self.assertEqual(stats["excluded_ids"], [3])
        self.assertEqual(stats["duplicate_ids"], [2])
        self.assertNotEqual(history.identity(self.row), history.identity(other))

    def test_success_records_history_and_reexport_is_optional(self):
        self.save([self.row], track_export=True)
        self.assertIn(history.identity(self.row), history.previous())
        with self.assertRaises(excel.NoExportablePhotos):
            self.save([self.row], exclude_exported=True)
        self.save([self.row], exclude_exported=False)
        imported = exported_rows(self.out)
        self.assertEqual(imported[0]["address"], self.row["address"])

    def test_failed_export_never_marks_history(self):
        with patch.object(excel, "_embed", return_value=False):
            with self.assertRaises(excel.NoExportablePhotos):
                self.save([self.row], track_export=True)
        self.assertEqual(history.previous(), set())

    def test_date_range_and_latest_date(self):
        rows = [self.row, dict(self.row, created_at="2026-12-24T10:00:00")]
        self.assertEqual(history.select_dates(rows, latest_only=True), rows[1:])
        self.assertEqual(history.select_dates(rows, date_from="2026-12-23", date_to="2026-12-23"), rows[:1])
        self.assertEqual(history.select_dates(rows, date_from="2026-12-25"), [])
        for start,end in (("oops", ""), ("2026-12-25", "2026-12-23")):
            with self.assertRaises(ValueError):
                history.select_dates(rows, date_from=start, date_to=end)
