"""Historical full-review routes: temporary DB, no network or browser."""
import threading
import unittest
from unittest.mock import patch

import tests
import run
from server import store
from tests import test_record_retry as single


class LegacyReviewRouteTests(unittest.TestCase):
    create = single.RecordRetryTests.create

    def setUp(self):
        single.RecordRetryTests.setUp(self)
        self.enterContext(patch.object(run.excel_export, "backfill_status", return_value={"running": False}))
        self.enterContext(patch.object(run, "_addr_correct_snapshot", return_value={"running": False}))
        self.enterContext(patch.object(run.blind_review, "_busy", threading.Lock()))

    def preview(self, ids, **kwargs):
        return self.client.post("/api/legacy-reviews/plan", json={
            "ids": ids, "price_min": 0, "price_max": 5000, **kwargs})

    def submit(self, items, **kwargs):
        return self.client.post("/api/legacy-reviews", json={
            "items": items, "price_min": 0, "price_max": 5000, **kwargs})

    def test_preview_and_start_do_not_claim_and_override_saved_budget_explicitly(self):
        row = self.create(conclusion="待核查", budget=(0, 6000))
        preview = self.preview([row["id"]])
        self.assertEqual(preview.status_code, 200, preview.text)
        item, = preview.json()["items"]
        self.assertTrue(item["eligible"])
        self.assertEqual(item["budget"], [0, 5000])
        self.assertEqual(item["phase"], "listing")
        self.assertEqual(store.get_record(row["id"]), row)
        response = self.submit([item])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["accepted"], [row["id"]])
        self.assertEqual(response.json()["mode"], "legacy_full_review")
        self.start.assert_called_once()
        self.assertEqual(store.get_record(row["id"]), row)

    def test_busy_never_starts_or_changes_record(self):
        row = self.create(conclusion="待人工", budget=None)
        item, = self.preview([row["id"]]).json()["items"]
        checks = (
            patch.object(run, "task_running", return_value=True),
            patch.object(run.address_evidence, "running", return_value=True),
            run._email_record_lock,
            patch.object(run.excel_export, "backfill_status", return_value={"running": True}),
            patch.object(run, "_addr_correct_snapshot", return_value={"running": True}),
            run.blind_review._busy,
        )
        for busy in checks:
            with busy:
                response = self.submit([item])
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(store.get_record(row["id"]), row)
        self.start.assert_not_called()

    def test_invalid_preview_and_start_are_rejected(self):
        for body in ({}, {"ids": [True], "price_min": 0, "price_max": 5000},
                     {"ids": [1], "price_min": 0, "price_max": False}):
            response = self.client.post("/api/legacy-reviews/plan", json=body)
            self.assertEqual(response.status_code, 400, response.text)
        for body in ({}, {"items": [], "price_min": 0, "price_max": 5000}):
            response = self.client.post("/api/legacy-reviews", json=body)
            self.assertEqual(response.status_code, 400, response.text)
        self.start.assert_not_called()

    def test_nonhistorical_and_stale_records_never_launch(self):
        row = self.create(conclusion="待核查")
        item, = self.preview([row["id"]]).json()["items"]
        store.update_record(row["id"], notes="edited after confirmation")
        edited = store.get_record(row["id"])
        response = self.submit([item])
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["accepted"], [])
        self.assertEqual(store.get_record(row["id"]), edited)
        self.start.assert_not_called()

    def test_ordinary_retry_cannot_use_client_mode_to_upgrade_legacy_status(self):
        row = self.create(conclusion="待核查")
        item, = self.preview([row["id"]]).json()["items"]
        response = self.client.post(f"/api/records/{row['id']}/retry", json={
            **item, "mode": "legacy_full_review", "price_min": 0, "price_max": 5000})
        self.assertEqual(response.status_code, 409, response.text)
        self.start.assert_not_called()
        self.assertEqual(store.get_record(row["id"]), row)
