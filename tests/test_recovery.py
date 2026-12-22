"""使用临时库验证任务切换、断点、同房号续查和商户分流。"""
import json
import unittest
from unittest.mock import patch

from tests import test_listing_pipeline as fixtures
from server import pipeline, store, recovery

PASS = dict(status="pass", message="verified", screenshot="")
BUDGET = (500, 2000)
DOMAIN = {"commercialcafe": "commercialcafe.com"}


class RecoveryTests(unittest.TestCase):
    setUp = fixtures.ListingPipelineTests.setUp
    run_listing = fixtures.ListingPipelineTests.run_listing

    def resume(self, detail=None):
        runner = pipeline.TaskRunner("second", dict(city="Birmingham", state="AL",
            source="commercialcafe", price_min=500, price_max=2000, workers=1, target=1))
        with patch.object(pipeline.commercialcafe, "search_candidates",
                          return_value=dict(status="pass", candidates=[], message="end", screenshot="", total_pages=1)), (
            patch.object(pipeline.commercialcafe, "fetch_broker_info", return_value=detail)) as fetch:
            runner.run()
        logs = str(runner.history)
        self.assertNotIn("Traceback", logs)
        return fetch

    def test_suite_checkpoint(self):
        pending = dict(status="suspect", message="network",
                       smarty_retry=dict(kind="network", attempts=3, retryable=True))
        with patch.object(pipeline.smarty_retry, "verify_address", side_effect=[
                dict(status="fail", message="Missing suite", smarty_retry=dict(kind="missing_suite")), pending]):
            row = self.run_listing("commercialcafe", {"spaces":[fixtures.suite(101, 800, 1250)]})
        self.assertEqual(row["conclusion"], "待重试")
        resume = json.loads(row["price_check"])["smarty_resume"]
        self.assertTrue(resume["suite"])
        self.assertFalse(list(recovery.due("Birmingham", "AL", BUDGET, DOMAIN, DOMAIN)))
        resume["after"] = 1
        store.update_record(row["id"], price_check={"smarty_resume":resume})
        self.assertFalse(list(recovery.due("Birmingham", "TX", BUDGET, DOMAIN, DOMAIN)))
        self.assertFalse(list(recovery.due("Birmingham", "AL", (0, 100), DOMAIN, DOMAIN)))
        fetch = self.resume()
        fetch.assert_not_called()
        pipeline.smarty.verify_address.assert_called_once()
        self.assertIn("Ste 101", pipeline.smarty.verify_address.call_args.args[0])
        after = store.get_record(row["id"])
        self.assertEqual(after["conclusion"], "通过", after.get("notes"))
        self.assertEqual(after["price_history"][-1]["conclusion"], "待重试")
        self.assertEqual(len(after["quality"]["smarty_checks"]), 3)

    def test_new_missing_quote_is_rejected_and_historical_pending_is_not_reopened(self):
        row = self.run_listing("commercialcafe", {"spaces":[fixtures.suite(101, 800, None)]})
        self.assertEqual(row["conclusion"], "不通过")
        self.assertNotIn("review_after", json.loads(row["price_check"] or "{}"))
        store.update_record(row["id"], conclusion="待核查",
                            price_check={"budget": list(BUDGET), "monthly": [], "review_after": 1})
        historical = store.get_record(row["id"])
        self.assertFalse(list(recovery.due("Birmingham", "AL", BUDGET, DOMAIN, DOMAIN)))
        fetch = self.resume({"address":row["address"],"spaces":[fixtures.suite(101, 800, 1250)]})
        fetch.assert_not_called()
        pipeline.smarty.verify_address.assert_not_called()
        self.assertEqual(store.get_record(row["id"]), historical)

    def test_ambiguous_delivery_never_auto_replays(self):
        for kind in ("quota", "auth"):
            self.assertEqual(recovery.smarty_marker({"kind":kind}, BUDGET), {})
        for kind in ("uncertain_delivery", "service"):
            marker = recovery.smarty_marker({"kind":kind}, BUDGET)
            self.assertTrue(marker["smarty_hold"])
        self.assertTrue(recovery.smarty_marker({"kind":"network","retryable":True},
                                                BUDGET, resumed=True)["smarty_hold"])

    def test_business_unclear(self):
        pipeline.streetview.check_street_view.return_value = dict(PASS, status="suspect",
            business=dict(status="suspect",reason="首层遮挡"))
        row = self.run_listing("commercialcafe", {"spaces":[fixtures.suite(101, 800, 1250)]})
        self.assertEqual(row["conclusion"], "不通过")
        self.assertIn("首层遮挡",row["notes"])
        self.assertTrue(pipeline.streetview.check_street_view.call_args.kwargs["check_business"])

    def test_business_fails_without_permanent_building_ban(self):
        pipeline.streetview.check_street_view.return_value = dict(PASS, status="fail",
            business=dict(status="fail",reason="心理咨询"))
        row = self.run_listing("commercialcafe", {"spaces":[fixtures.suite(101, 800, 1250)]})
        self.assertEqual(row["conclusion"], "不通过")
        self.assertFalse(store.is_failed_address(row["address"])[0])

    def test_checkpoint_expiry_and_manual_edits(self):
        from server.listing_quality import Evidence
        card = dict(address="123 Example St, Birmingham, AL 35203", source="commercialcafe",
                    listing_url="https://www.commercialcafe.com/listing/test", price="$1200/MO", area="800")
        ev = Evidence(card)
        ev.assess()
        rid = store.insert_record(dict(card, quality=ev.snapshot()))
        marker = recovery.smarty_marker({"kind":"network","retryable": True}, BUDGET)
        store.update_record(rid, conclusion="待重试", price_check=marker)
        self.assertTrue(store.has_record_for_address(card["address"], card["listing_url"], budget=(0, 5000)))
        marker["smarty_resume"]["after"] = 1
        store.update_record(rid, price_check=marker)
        row = store.get_record(rid)
        with patch("server.store.time.time", return_value=marker["smarty_resume"]["expires"]):
            self.assertFalse(store.claim_recovery(row, set(), BUDGET))
        store.update_record(rid, email="user@example.org")
        self.assertFalse(store.claim_recovery(row, set(), BUDGET))
        self.assertFalse(list(recovery.due("Birmingham","AL",BUDGET,DOMAIN,DOMAIN)))

    def test_running_job_protects_record_ids(self):
        import run
        with patch.object(run, "task_running", return_value=True):
            for call, arg in ((run.api_record_delete, 1), (run.api_records_delete_batch, {"ids":[1]}),
                              (run.api_history_clear, {})):
                with self.assertRaises(run.HTTPException) as raised:
                    call(arg)
                self.assertEqual(raised.exception.status_code, 409)

    def test_fresh_same_unit_use_conflict(self):
        from server.listing_quality import Evidence
        card = dict(address="123 Example St Suite 101, Birmingham, AL 35203",
                    source="commercialcafe", price="$1200/MO", area="800", use_type="Office")
        for use in ("Retail", "Medical Office", "Dental Office"):
            ev = Evidence(card)
            ev.assess()
            ev.compare([dict(card, source="crexi", use_type=use)])
            self.assertTrue(any("用途" in reason for reason in ev.conflicts), use)

    def test_resume_preserves_campus_but_rechecks_comparisons(self):
        from server.listing_quality import Evidence
        card = dict(address="123 Example St, Birmingham, AL 35203", source="commercialcafe",
                    listing_url="https://www.commercialcafe.com/listing/test", price="$1200/MO", area="800",
                    building_source="https://www.commercialcafe.com/listing/campus", spaces_total=3,
                    spaces_incomplete=True)
        ev = Evidence(card)
        ev.assess()
        q = ev.snapshot()
        q["comparisons"] = [{"source":"crexi"}]
        row = store.get_record(store.insert_record(dict(card, quality=q)))
        _, current, _ = recovery.restore(row)
        fresh = current.snapshot()
        for key in ("building_source", "spaces_total", "spaces_incomplete"):
            self.assertEqual(fresh[key], card[key])
        self.assertTrue(fresh["shared_gallery"])
        self.assertFalse(fresh["comparisons"])
