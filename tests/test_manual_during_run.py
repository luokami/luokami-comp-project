"""移除人工判定后保护旧记录及自动任务。只使用临时数据库。"""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import tests
import run
from server import config, store


class ManualReviewTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(config, "DB_PATH", Path(temp) / "app.db"))
        self.enterContext(patch.object(run, "task_running", return_value=True))
        self.enterContext(patch.object(run, "recheck_status", return_value={"running": False}))
        store.init_db()
        self.addr = "123 Main St, Birmingham, AL 35203"
        self.rid = store.insert_record(dict(address=self.addr, source="crexi", listing_url="https://example.org/1"))
        self.row = store.get_record(self.rid)

    def decision(self, label, **changes):
        body = dict(manual_review=True, expected_created_at=self.row["created_at"],
                    expected_listing_url=self.row["listing_url"], expected_address=self.addr,
                    conclusion=label, reviewed=0)
        return run.api_record_update(self.rid, {**body, **changes})

    def test_removed_manual_choices_do_not_change_a_running_record(self):
        for label in ("通过", "不通过", "待人工"):
            with self.subTest(label=label):
                with self.assertRaises(run.HTTPException) as raised:
                    self.decision(label)
                self.assertEqual(raised.exception.status_code, 410)
                self.assertEqual(store.get_record(self.rid), self.row)
                self.assertFalse(store.is_known_address(self.addr))

    def test_busy_task_still_blocks_recheck_and_id_renumbering(self):
        with patch.object(run.proxy_runtime, "check_once") as probe:
            for fn, code in ((run.api_record_recheck34, 410), (run.api_record_delete, 409)):
                with self.assertRaises(run.HTTPException) as e:
                    fn(self.rid)
                self.assertEqual(e.exception.status_code, code)
            probe.assert_not_called()
        self.assertEqual(store.get_record(self.rid), self.row)

    def test_stale_identity_cannot_be_approved(self):
        with self.assertRaises(run.HTTPException) as e:
            self.decision("通过", expected_listing_url="https://example.org/changed")
        self.assertEqual(e.exception.status_code, 410)
        self.assertFalse(store.is_known_address(self.addr))

    def test_historical_manual_decision_and_independent_import_stay_protected(self):
        self.assertTrue(store.apply_manual_review(self.rid, "通过", "历史人工决定", dict(
            expected_created_at=self.row["created_at"], expected_listing_url=self.row["listing_url"],
            expected_address=self.addr)))
        historical = store.get_record(self.rid)
        store.import_known_addresses([self.addr])
        with self.assertRaises(run.HTTPException) as raised:
            self.decision("待人工")
        self.assertEqual(raised.exception.status_code, 410)
        with store.automatic_record_updates(), self.assertRaises(store.ManualReviewPreserved):
            store.update_record(self.rid, conclusion="不通过")
        self.assertEqual(store.get_record(self.rid), historical)
        self.assertTrue(store.is_known_address(self.addr))

    def test_legacy_recheck_respects_manual_policy_and_budget(self):
        data = dict(source="crexi", conclusion="不通过", step4="pass", notes="经营核查：首层办公布局、入口或经营状态未核实")
        for quality, reviewed, check, expected in (
                ({}, 0, {}, True),
                ({"admission_policy": "simple-office-v1"}, 0, {}, False),
                ({"terms": {"known_monthly": 6001}}, 0, {}, False),
                ({}, 1, {}, False), ({}, 0, {"manual": True}, False)):
            store.update_record(self.rid, **data, reviewed=reviewed, price_check=check, quality=quality)
            entries = store.city_listing_addresses("Birmingham", (0, 6000))
            self.assertEqual(entries[0][2], expected)

    def test_legacy_pending_manual_is_not_automatically_claimed(self):
        store.update_record(self.rid, conclusion="待人工", notes="历史待人工", price_check={})
        old = store.get_record(self.rid)
        self.assertFalse(store.claim_recovery(old, set(), (0, 5000), explicit=True))
        self.assertEqual(store.get_record(self.rid), old)
