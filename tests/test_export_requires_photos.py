from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import tests
from openpyxl import load_workbook
from PIL import Image
from server import excel_export as excel


class ExportPhotoGate(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.root / "export.xlsx"
        self.good = self.root / "r1_photo1.jpg"
        Image.new("RGB", (100, 70), "blue").save(self.good)
        self.row = dict(id=1, address="123 Main St", conclusion="通过", quality={},
                        screenshots=[str(self.good)])

    def test_export_excludes_empty_rows_and_renumbers(self):
        bad = dict(self.row, id=2, address="456 Main St", screenshots=[])
        stats = {}
        excel.export_records([bad, self.row], out_path=str(self.out),
                             allow_backfill=False, export_stats=stats)
        with self.out.open("rb") as stream:
            book = load_workbook(stream)
        sheet = book.worksheets[0]
        self.assertEqual(sheet.max_row, 2)
        self.assertEqual(sheet["B2"].value, 1)
        self.assertEqual(sheet["C2"].value, "123 Main St")
        self.assertEqual(len(sheet._images), 1)
        self.assertEqual(stats, dict(exported=1, excluded_ids=[2],
                                     duplicate_ids=[], previously_exported_ids=[]))
        book.close()

    def test_all_empty_or_failed_embedding_never_creates_export(self):
        with self.assertRaises(excel.NoExportablePhotos):
            excel.export_records([dict(self.row, screenshots=[])],
                                 out_path=str(self.out), allow_backfill=False)
        self.assertFalse(self.out.exists())
        with patch.object(excel, "_embed", return_value=False):
            with self.assertRaises(excel.NoExportablePhotos):
                excel.export_records([self.row], out_path=str(self.out), allow_backfill=False)
        self.assertFalse(self.out.exists())

    def test_unselected_street_or_corrupt_file_is_not_a_substitute(self):
        pending = self.root / "r1_maps_review_34_-118_10_abc_100.png"
        Image.new("RGB", (100, 70), "red").save(pending)
        self.good.write_bytes(b"broken")
        with self.assertRaises(excel.NoExportablePhotos):
            excel.export_records([dict(self.row, screenshots=[str(self.good), str(pending)])],
                                 out_path=str(self.out), allow_backfill=False)
