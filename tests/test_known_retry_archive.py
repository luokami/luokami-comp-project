"""已收录地址只归档待重试。真实队列和 SQLite，外网、浏览器及本地数据隔离。"""
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

import tests
from server import config, pipeline, record_retry, store
from tests import test_listing_pipeline as fixtures


class KnownRetryArchiveTests(unittest.TestCase):
    setUp = fixtures.ListingPipelineTests.setUp

    def add(self, number=101, status="待重试"):
        rid = store.insert_record(dict(
            address=f"{number} N Main St, Caldwell, ID 83605", source="cityfeet",
            listing_url=f"https://www.cityfeet.com/cont/listing/space-{number}",
            step1="warn：CityFeet 详情页 HTTP 403", agent="Avery Reed", phone="208-555-0123",
            email="avery@example.org", conclusion=status, quality={"evidence": ["原始核查"]}),
            budget=(300, 4800))
        self.assertGreater(rid, 0)
        return store.get_record(rid)

    def seed_known(self, row):
        # 模拟升级前库里同时存在收录和待重试，绕过导入时的即时归档。
        with closing(store._con()) as con, con:
            con.execute("INSERT INTO known_addresses(address_norm,raw) VALUES (?,?)",
                        (store.normalize(row["address"]), row["address"]))

    def test_import_preserves_evidence_ids_and_known_address_after_restart(self):
        row = self.add()
        other = self.add(1101)
        address = "101 North Main Street Suite 302, Caldwell, ID 83605-0101"
        screenshot = str(config.SHOTS_DIR / "r1_listing_1.jpg")
        store.update_record(row["id"], reviewed=1, notes="原始备注", step2="warn：暂时失败",
                            screenshots=[screenshot], price_check={"manual": True, "retry34": True})
        with closing(store._con()) as con, con:
            con.execute("UPDATE records SET email_trace=? WHERE id=?", ('{"origin":"saved"}', row["id"]))
        before = store.get_record(row["id"], include_trace=True)
        self.assertEqual(store.import_known_addresses([address, address]), 1)
        current = store.get_record(row["id"], include_trace=True)
        self.assertEqual(current["quality"]["email_trace"], {"origin": "saved"})
        self.assertEqual(current["screenshots"], [screenshot])
        self.assertEqual(current["conclusion"], "已收录")
        self.assertEqual(current["quality"]["known_archive"],
                         dict(previous_notes=before["notes"], reason=current["notes"]))
        self.assertEqual(current, dict(before, conclusion="已收录", retry34=False, notes=current["notes"],
                                       quality=dict(before["quality"], known_archive=current["quality"]["known_archive"])))
        self.assertFalse(record_retry.plan(current)["eligible"])
        self.assertEqual(store.import_known_addresses([address]), 0)
        self.assertEqual(store.archive_known_retries(), 0)
        store.init_db()
        self.assertTrue(store.is_known_address(row["address"]))
        self.assertEqual(store.get_record(row["id"], include_trace=True), current)
        self.assertEqual(store.list_records("待重试"), [dict(other, seq=other["id"])])
        stats = store.records_stats()
        self.assertEqual([stats[k] for k in ("total", "已收录", "待重试", "通过")], [2, 1, 1, 0])

    def test_non_retries_and_sequence_numbers_untouched(self):
        rows = [self.add(i, status) for i, status in enumerate(
            ("通过", "不通过", "核查中", "待人工", "待核查", "通过", "不通过"), 101)]
        pending = self.add(202)
        store.import_known_addresses([row["address"] for row in rows + [pending]])
        self.assertEqual(rows, [store.get_record(row["id"]) for row in rows])
        self.assertEqual(store.get_record(pending["id"])["conclusion"], "已收录")

    def test_edits_and_automatic_pass_archive_matching_retries(self):
        first, second, third = [self.add(n) for n in (101, 202, 303)]
        store.import_known_addresses(["99 Elm St, Caldwell, ID"])
        kid = store.list_known()[0]["id"]
        self.assertEqual(store.update_known_address(kid, first["address"]), "ok")
        self.assertEqual(store.get_record(first["id"])["conclusion"], "已收录")
        self.assertEqual(store.update_known_batch([dict(id=kid, address=second["address"])])["ok"], 1)
        self.assertEqual(store.get_record(second["id"])["conclusion"], "已收录")
        passed = self.add(404, "核查中")
        store.set_record_display_address(passed["id"], third["address"])
        store.finalize_automatic_pass(passed["id"], third["address"])
        self.assertEqual(store.get_record(third["id"])["conclusion"], "已收录")
        self.assertEqual(store.get_record(passed["id"])["conclusion"], "通过")

    def test_changed_or_cancelled_ticket_and_claimed_records(self):
        row, running, interrupted = self.add(), self.add(202), self.add(303)
        self.seed_known(row)
        self.assertEqual(store.archive_known_retries(expected_record=row, cancelled=lambda: True), 0)
        store.update_record(row["id"], notes="排队期间修改")
        self.assertEqual(store.archive_known_retries(expected_record=row), 0)
        self.assertEqual(store.archive_known_retries(), 1)
        for ticket in (running, interrupted):
            self.assertTrue(store.claim_recovery(ticket, set(), (300, 4800), explicit=True))
            claimed = store.get_record(ticket["id"])
            store.import_known_addresses([ticket["address"]])
            self.assertEqual(store.get_record(ticket["id"]), claimed)
            self.assertEqual(claimed["conclusion"], "核查中")
        store.update_record(running["id"], conclusion="待重试", notes="超时")
        self.assertEqual(store.get_record(running["id"])["conclusion"], "已收录")
        self.assertEqual(store.get_record(interrupted["id"])["conclusion"], "核查中")
        self.assertEqual(store.flush_running_records(interrupted["id"]), 1)
        self.assertEqual(store.get_record(interrupted["id"])["conclusion"], "已收录")

    def test_restart_only_archives_interrupted_known_records(self):
        running = self.add(101, "核查中")
        unrelated = self.add(202, "核查中")
        store.import_known_addresses([running["address"]])
        self.assertEqual(store.get_record(running["id"]), running)
        store.init_db()
        self.assertEqual(store.get_record(running["id"])["conclusion"], "已收录")
        self.assertTrue(store.is_known_address(running["address"]))
        self.assertEqual(store.get_record(unrelated["id"])["conclusion"], "待重试")

    def test_running_trace_survives_archival_only_for_unchanged_contacts(self):
        update, flush, restart, changed, unrelated = [self.add(i, "核查中") for i in range(101, 106)]
        with closing(store._con()) as con, con:
            con.execute("UPDATE records SET email_trace=?", ('{"origin":"saved"}',))
        store.import_known_addresses([row["address"] for row in (update, flush, restart, changed)])
        store.update_record(update["id"], conclusion="待重试", notes="旧备注")
        store.update_record(changed["id"], conclusion="待重试", phone="208-555-0199")
        store.flush_running_records(flush["id"])
        store.init_db()
        for row in (update, flush, restart):
            archived = store.get_record(row["id"], include_trace=True)
            self.assertEqual(archived["conclusion"], "已收录")
            self.assertEqual(archived["quality"]["email_trace"], {"origin": "saved"})
        for row in (changed, unrelated):
            self.assertNotIn("email_trace", store.get_record(row["id"], include_trace=True)["quality"])
        archived = store.get_record(update["id"])
        store.update_record(archived["id"], expected_record=archived, quality={}, phone="208-555-0188")
        quality = store.get_record(archived["id"], include_trace=True)["quality"]
        self.assertEqual(quality["known_archive"]["previous_notes"], "旧备注")
        self.assertNotIn("email_trace", quality)

    def test_worker_only_archives_queued_snapshot_without_service_calls(self):
        row, other = self.add(), self.add(202)
        runner = pipeline.TaskRunner("known", record_retry.prepare(row)["params"])
        self.seed_known(row)
        self.seed_known(other)
        with patch.object(runner, "_source_detail") as detail:
            runner.run()
        self.assertEqual(store.get_record(row["id"])["conclusion"], "已收录", str(runner.history))
        self.assertEqual(store.get_record(other["id"]), other)
        self.assertEqual(runner.approved, 0)
        self.assertFalse(runner._attempted_ids)
        for mock in (detail, pipeline.smarty.verify_address, pipeline.streetview.check_street_view,
                     pipeline.deepseek_client.check_office_photos, pipeline.opencorporates.check_duplicates):
            mock.assert_not_called()

    def test_import_and_archive_rollback_together(self):
        row = self.add()
        with closing(store._con()) as con, con:
            con.execute("""CREATE TRIGGER prevent_archive BEFORE UPDATE OF conclusion ON records
                           WHEN NEW.conclusion='已收录' BEGIN SELECT RAISE(ABORT,'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            store.import_known_addresses([row["address"]])
        self.assertFalse(store.is_known_address(row["address"]))
        self.assertEqual(store.get_record(row["id"]), row)
