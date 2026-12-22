"""显式补图入口只选择通过记录，不触及真实数据库或网站。"""
import unittest
from unittest.mock import Mock, patch

import tests
import run
from fastapi import HTTPException


class PhotoBackfillAPITests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(run, "task_running", return_value=False))
        self.enterContext(patch.object(run, "recheck_status", return_value={}))
        self.enterContext(patch.object(run.address_evidence, "running", return_value=False))
        self.rows = self.enterContext(patch.object(run.store, "list_records", return_value=[
            {"id": 1, "conclusion": "通过"}, {"id": 2, "conclusion": "通过"}]))
        self.start = self.enterContext(patch.object(run.excel_export, "start_photo_backfill_async", return_value=True))
        self.enterContext(patch.object(run.excel_export, "backfill_status", return_value={"running": True}))

    def test_paid_visual_work_requires_explicit_option(self):
        self.assertTrue(run.api_photo_backfill({})["ok"])
        self.rows.assert_called_once_with(conclusion="通过")
        self.assertIs(self.start.call_args.kwargs["allow_streetview"], False)
        run.api_photo_backfill({"ids": [2], "allow_streetview": True})
        self.start.assert_called_with([{"id": 2, "conclusion": "通过"}], allow_streetview=True)

    def test_active_collection_rejects_without_reading_records(self):
        with patch.object(run, "task_running", return_value=True), self.assertRaises(HTTPException) as error:
            run.api_photo_backfill({"allow_streetview": True})
        self.assertEqual(error.exception.status_code, 409)
        self.rows.assert_not_called()
        self.start.assert_not_called()

    def test_invalid_choices_do_not_start_work(self):
        for body in ({"allow_streetview": "yes"}, {"ids": []}, {"ids": [True]}, {"ids": [0]}):
            with self.subTest(body=body), self.assertRaises(HTTPException) as error:
                run.api_photo_backfill(body)
            self.assertEqual(error.exception.status_code, 400)
        self.start.assert_not_called()

    def test_missing_selected_record_does_not_start(self):
        with self.assertRaises(HTTPException) as error:
            run.api_photo_backfill({"ids": [999]})
        self.assertEqual(error.exception.status_code, 404)
        self.start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
