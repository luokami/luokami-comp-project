import unittest
from unittest.mock import patch

import tests
import run
from fastapi import HTTPException


class ExportApiFilters(unittest.TestCase):
    def setUp(self):
        self.rows = [dict(id=n, created_at=f"2026-12-{day}T10:00:00", conclusion="通过")
                     for n,day in ((1,23),(2,24))]
        self.enterContext(patch.object(run.store, "list_records", return_value=self.rows))
        def export(records, **kwargs):
            kwargs["export_stats"].update(exported=len(records), excluded_ids=[],
                                         duplicate_ids=[], previously_exported_ids=[])
            return "test.xlsx"
        self.export = self.enterContext(patch.object(run.excel_export, "export_records", side_effect=export))

    def test_latest_and_previous_option_reach_exporter(self):
        response = run.api_export(latest_only=True, exclude_exported=True)
        self.assertEqual(self.export.call_args.args[0], self.rows[1:])
        self.assertTrue(self.export.call_args.kwargs["exclude_exported"])
        self.assertTrue(self.export.call_args.kwargs["track_export"])
        self.assertEqual(response.headers["X-Export-Count"], "1")

    def test_selected_records_obey_dates(self):
        run.api_export(ids="1,2", by="physical", date_from="2026-12-23", date_to="2026-12-23")
        self.assertEqual(self.export.call_args.args[0], self.rows[:1])

    def test_bad_or_empty_date_selection_never_exports(self):
        for options, status in ((dict(date_from="invalid"),400),
                                (dict(date_from="2026-12-25",date_to="2026-12-23"),400),
                                (dict(date_from="2026-12-25"),404)):
            with self.assertRaises(HTTPException) as caught:
                run.api_export(**options)
            self.assertEqual(caught.exception.status_code, status)
        self.export.assert_not_called()
