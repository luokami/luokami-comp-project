"""临时库与模拟请求，验证补联在硬条件核查之后。"""
import unittest
from unittest.mock import patch

from tests import test_listing_pipeline as fixtures
from server import config, pipeline, record_retry, store


class LateContactTests(unittest.TestCase):
    def setUp(self):
        fixtures.ListingPipelineTests.setUp(self)
        self.enterContext(patch.multiple(config, PHONE_ENRICH_PAID=True, APOLLO_API_KEY="offline"))
        self.email = self.enterContext(patch.object(pipeline.email_enrich, "after_pass"))
        self.public = self.enterContext(patch.object(pipeline.Evidence, "supplement_public"))
        self.profile = self.enterContext(patch.object(pipeline.Evidence, "supplement"))
        self.phone = self.enterContext(patch.object(pipeline.Evidence, "collect_phone"))

    def listing(self):
        return fixtures.ListingPipelineTests.run_listing(
            self, "crexi", dict(agent="Avery Reed", broker_license="12345678",
                                profile_url="https://www.crexi.com/brokers/avery?tracking=hidden"),
            address="123 Example St Ste 101, Birmingham, AL 35203", spaces=[fixtures.suite(101, 800, 1250)])

    def no_lookup(self):
        for mock in (self.public, self.profile, self.phone, self.email):
            mock.assert_not_called()

    def test_address_failure(self):
        pipeline.smarty.verify_address.return_value = dict(status="fail", message="invalid")
        self.assertNotEqual(self.listing()["conclusion"], "通过")
        self.no_lookup()

    def test_street_failure(self):
        pipeline.streetview.check_street_view.return_value = dict(status="fail", message="wrong building")
        self.assertNotEqual(self.listing()["conclusion"], "通过")
        self.no_lookup()

    def test_company_failure(self):
        pipeline.opencorporates.check_duplicates.return_value = dict(status="fail", message="too many")
        self.assertNotEqual(self.listing()["conclusion"], "通过")
        self.no_lookup()

    def test_stopped_at_photo_gate_does_not_start_lookups(self):
        create = pipeline.TaskRunner
        def runner(*args):
            task = create(*args)
            def stop_at_gate(row):
                task.stopped = True
                return 3
            pipeline._approval_photo_count.side_effect = stop_at_gate
            return task
        with patch.object(pipeline, "TaskRunner", side_effect=runner):
            self.assertEqual(self.listing()["conclusion"], "通过")
        self.no_lookup()

    def test_order_on_success(self):
        calls = []
        def photos(row):
            calls.append("photos" if all(row[k].startswith("pass") for k in ("step2", "step3", "step4")) else "early")
            return 3
        pipeline._approval_photo_count.side_effect = photos
        self.public.side_effect = lambda *a: calls.append("public")
        self.profile.side_effect = lambda *a, **kw: calls.append("profile")
        self.phone.side_effect = lambda *a, **kw: calls.append("paid" if kw.get("allow_paid") else "free")
        self.assertEqual(self.listing()["conclusion"], "通过")
        self.assertEqual(calls, ["photos", "public", "profile", "free", "paid"])

    def test_photo_retry_recovers_broker_identity_and_calls_once(self):
        pipeline._approval_photo_count.return_value = 1
        row = self.listing()
        self.no_lookup()
        self.assertEqual(row["conclusion"], "待重试")
        params = record_retry.prepare(store.get_record(row["id"]))["params"]
        self.assertTrue(params["_retry_ticket"].resume["skip_smarty"])
        pipeline._approval_photo_count.return_value = 3
        with patch.object(pipeline.TaskRunner, "_retry_photo_evidence", return_value=([], [])):
            runner = pipeline.TaskRunner("offline-retry", params)
            runner.run()
        self.assertEqual(store.get_record(row["id"])["conclusion"], "通过",
                         [event.get("message") for event in runner.history])
        self.public.assert_called_once()
        self.profile.assert_called_once()
        saved = self.public.call_args.args[0]
        self.assertEqual(saved["broker_license"], "12345678")
        self.assertEqual(saved["profile_url"], "https://www.crexi.com/brokers/avery")
        self.assertEqual(pipeline.smarty.verify_address.call_count, 1)
        self.assertEqual(pipeline.opencorporates.check_duplicates.call_count, 1)
