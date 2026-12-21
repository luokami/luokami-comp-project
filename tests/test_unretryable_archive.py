"""缺少原挂牌身份或原预算的历史记录归档，临时 SQLite，不访问网络。"""
import time
import unittest
from contextlib import closing

import tests
from server import config, record_retry, store
from tests import test_listing_pipeline as fixtures


class UnretryableArchiveTests(unittest.TestCase):
    setUp = fixtures.ListingPipelineTests.setUp

    def add(self, number, *, linked=False, status="待重试", budget=None, **fields):
        rid = store.insert_record(dict(
            address=f"{number} Main St, Caldwell, ID 83605", source="crexi",
            listing_url=f"https://www.crexi.com/lease/properties/{number}" if linked else "",
            agent="Avery Reed", email="avery@example.org", phone="208-555-0191",
            step1="warn：详情页 502", conclusion=status, **fields), budget=budget)
        self.assertGreater(rid, 0)
        return store.get_record(rid)

    def test_cleanup_only_missing_identity_and_preserves_evidence(self):
        row = self.add(101, quality={"evidence": ["报价未核实"]})
        store.update_record(row["id"], notes="原备注", screenshots=[str(config.SHOTS_DIR / "r1_listing.jpg")],
                            price_check={"budget": [50, 1200]})
        with closing(store._con()) as con, con:
            con.execute("UPDATE records SET email_trace=?", ('{"origin":"saved"}',))
        before = store.get_record(row["id"], include_trace=True)
        snapshot = store.get_record(row["id"])
        protected = [self.add(102, linked=True, budget=(50, 1200)), self.add(103, status="核查中"),
                     self.add(104, status="通过"), self.add(105, status="不通过"),
                     self.add(106, quality={"smarty_checks": [{"kind": "uncertain_delivery"}]}),
                     self.add(107, quality={"retry_context": {"smarty_retry_after": time.time() + 600}})]
        manual = self.add(108)
        store.update_record(manual["id"], reviewed=1)
        protected.append(store.get_record(manual["id"]))
        self.assertFalse(record_retry.plan(protected[0])["requires_budget"])
        self.assertEqual(store.archive_unretryable_retries(expected_record=snapshot, cancelled=lambda: True), 0)
        self.assertEqual(store.archive_unretryable_retries(expected_record=snapshot), 1)
        self.assertEqual(store.archive_unretryable_retries(), 0)
        archive = dict(kind="missing_identity", previous_notes="原备注", reason=record_retry.MISSING_IDENTITY)
        self.assertEqual(store.get_record(row["id"], include_trace=True),
                         dict(before, conclusion="无法重试", notes=archive["reason"],
                              quality=dict(before["quality"], retry_archive=archive)))
        self.assertEqual([store.get_record(item["id"]) for item in protected], protected)
        self.assertEqual(store.records_stats()["无法重试"], 1)
        self.assertEqual(store.count_known(), 0)

    def test_missing_budget_archive_keeps_evidence_and_explicit_legacy_plan(self):
        row = self.add(101, linked=True)
        store.update_record(row["id"], notes="原报价待补", step2="warn：连接失败")
        with closing(store._con()) as con, con:
            con.execute("UPDATE records SET email_trace=?", ('{"origin":"saved"}',))
        snapshot = store.get_record(row["id"])
        self.assertTrue(record_retry.plan(snapshot)["requires_budget"])
        self.assertEqual(record_retry.plan(snapshot, budget=(100, 2000))["budget"], [100, 2000])
        self.assertEqual(store.archive_unretryable_retries(expected_record=snapshot), 1)
        self.assertEqual(store.archive_unretryable_retries(), 0)
        current = store.get_record(row["id"], include_trace=True)
        archive = dict(kind="missing_budget", reason="历史记录未保存原预算，无法自动核查", previous_notes="原报价待补")
        self.assertEqual(current, dict(snapshot, conclusion="无法重试", notes=archive["reason"],
                                       quality=dict(snapshot["quality"], retry_archive=archive,
                                                    email_trace={"origin": "saved"})))
        store.update_record(row["id"], quality={}, phone="208-555-0133")
        self.assertEqual(store.get_record(row["id"])["quality"]["retry_archive"], archive)
        self.assertEqual(store.list_records("待重试"), [])

    def test_missing_budget_on_finish_interruption_and_identity_repair(self):
        finished, interrupted = [self.add(n, linked=True, status="核查中") for n in (101, 102)]
        store.update_record(finished["id"], conclusion="待重试")
        store.flush_running_records(interrupted["id"])
        incomplete = self.add(103)
        store.update_record(incomplete["id"], notes="原始备注")
        self.assertEqual(store.archive_unretryable_retries(), 1)
        store.update_record(incomplete["id"], listing_url="https://www.crexi.com/lease/properties/103", quality={})
        for row in (finished, interrupted, incomplete):
            current = store.get_record(row["id"])
            self.assertEqual(current["conclusion"], "无法重试")
            self.assertEqual(current["quality"]["retry_archive"]["kind"], "missing_budget")
        self.assertEqual(current["quality"]["retry_archive"]["previous_notes"], "原始备注")

    def test_finish_interrupt_restart_and_known_priority(self):
        finished, interrupted, restart, duplicate = [self.add(i, status="核查中") for i in range(101, 105)]
        store.import_known_addresses([duplicate["address"]])
        with closing(store._con()) as con, con:
            con.execute("UPDATE records SET email_trace=?", ('{"origin":"saved"}',))
        store.update_record(finished["id"], conclusion="待重试", notes="502")
        store.flush_running_records(interrupted["id"])
        store.init_db()
        for row in (finished, interrupted, restart):
            current = store.get_record(row["id"], include_trace=True)
            self.assertEqual(current["conclusion"], "无法重试")
            self.assertEqual(current["quality"]["email_trace"], {"origin": "saved"})
        self.assertEqual(store.get_record(duplicate["id"])["conclusion"], "已收录")
        store.import_known_addresses([restart["address"]])
        store.init_db()
        self.assertTrue(store.is_known_address(restart["address"]))

    def test_stale_snapshot_then_identity_repair_reopens_only_eligible(self):
        row = self.add(101, linked=True, budget=(100, 2000))
        store.update_record(row["id"], address="101 Main St", notes="原备注")
        self.assertEqual(store.archive_unretryable_retries(expected_record=row), 0)
        self.assertEqual(store.archive_unretryable_retries(), 1)
        archived = store.get_record(row["id"])
        self.assertTrue(store.update_record(row["id"], expected_record=archived, quality={},
                                            address=row["address"], notes=archived["notes"]))
        restored = store.get_record(row["id"])
        self.assertEqual(restored["conclusion"], "待重试")
        self.assertEqual(restored["notes"], "原备注")
        self.assertEqual(record_retry.plan(restored)["budget"], [100, 2000])

    def test_multiple_edits_never_erase_original_rejection(self):
        for number, quality in enumerate(({"conflicts": ["冲突"]}, {"business": {"status": "fail"}},
                                          {"terms": {"office_status": "exclude"}}), 101):
            row = self.add(number, quality=quality)
            self.assertEqual(store.archive_unretryable_retries(expected_record=row), 1)
            store.update_record(row["id"], phone="208-555-0111", quality={})
            store.update_record(row["id"], listing_url=f"https://www.crexi.com/lease/properties/{number}",
                                quality={})
            current = store.get_record(row["id"])
            self.assertEqual(current["conclusion"], "无法重试")
            self.assertTrue(current["quality"]["retry_archive"]["blocked_reason"])

    def test_edit_retains_original_suite_for_conflict_check_only(self):
        row = self.add(205, linked=True, quality={"unit": "101"}, budget=(100, 2000))
        store.update_record(row["id"], address="205 Main St")
        self.assertEqual(store.archive_unretryable_retries(), 1)
        store.update_record(row["id"], phone="208-555-0188", quality={})
        store.update_record(row["id"], address="205 Main St Suite 103, Caldwell, ID 83605", quality={})
        self.assertEqual(store.get_record(row["id"])["conclusion"], "无法重试")
        store.update_record(row["id"], address="205 Main St Suite 101, Caldwell, ID 83605", quality={})
        corrected = store.get_record(row["id"])
        self.assertEqual(corrected["conclusion"], "待重试")
        self.assertNotIn("unit", corrected["quality"])
