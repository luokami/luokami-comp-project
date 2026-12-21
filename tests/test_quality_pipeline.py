"""End-to-end quality checks with isolated SQLite, mocked services and blocked network."""
import unittest
from unittest.mock import patch

from tests import test_listing_pipeline as fx
from server import pipeline, store
from server.listing_quality import Evidence, Observations, standard_matches
from server.steps import smarty


BASE = "123 Example St, Birmingham, AL 35203"
UNIT = "123 Example St Suite 102, Birmingham, AL 35203"
USPS = "123 EXAMPLE ST STE 102, BIRMINGHAM AL 35203-1234"


class QualityTests(unittest.TestCase):
    def setUp(self):
        fx.ListingPipelineTests.setUp(self)

    def run_case(self, detail, **fields):
        return fx.ListingPipelineTests.run_listing(self, "commercialcafe", detail, **fields)

    def test_cross_source_card_uses_only_exact_space(self):
        obs = Observations()
        obs.observe(dict(address=BASE, area="500", price="$700/MO", agent="Avery Reed",
                         email="avery@example.org", listing_url="https://www.crexi.com/test",
                         spaces=[fx.suite(101, 500, 700), fx.suite(102, 1200, 1500)]), "crexi")
        with patch.object(pipeline, "Observations", return_value=obs):
            row = self.run_case({"spaces": [fx.suite(102, 1200, 1500)]})
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual(row["email"], "avery@example.org")
        quality = row["quality"]
        self.assertEqual(quality["comparisons"][0]["monthly"], 1500)
        self.assertEqual(quality["contacts"]["email"]["source"], "crexi")
        self.assertEqual(quality["missing"], ["电话"])

    def test_conflict_preserves_both_quotes_and_stops_before_services(self):
        obs = Observations()
        obs.observe(dict(address=UNIT.replace("Suite ", "#"), area="1200", price="$1700/MO"), "crexi")
        with patch.object(pipeline, "Observations", return_value=obs):
            row = self.run_case({"spaces": [fx.suite(102, 1200, 1500)]})
        self.assertEqual(row["conclusion"], "不通过")
        self.assertEqual(row["quality"]["terms"]["base_monthly"], 1500)
        self.assertEqual(row["quality"]["comparisons"][0]["monthly"], 1700)
        self.assertIn("月租", row["notes"])
        pipeline.smarty.verify_address.assert_not_called()

    def test_ambiguous_totals_do_not_exclude_a_valid_smaller_suite(self):
        invalid = dict(fx.suite(102, 1200, 1400), rate="$24/SF/YR")
        row = self.run_case({"spaces": [invalid, fx.suite(101, 700, 1200)]})
        self.assertEqual(row["quality"]["unit"], "101")
        self.assertEqual(row["area"], "700")
        self.assertIsNone(row["quality"]["spaces"][0]["monthly"])

    def test_disputed_total_is_not_definitely_over_budget(self):
        bad = dict(fx.suite(102, 1200, 2800), rate="$15/SF/YR")
        row = self.run_case({"spaces": [bad]})
        self.assertEqual(row["conclusion"], "不通过")
        self.assertIsNone(row["quality"]["terms"]["base_monthly"])
        pipeline.smarty.verify_address.assert_not_called()

    def test_wrong_building_or_dropped_unit_never_reaches_street_check(self):
        pipeline.smarty.verify_address.return_value = dict(status="pass", message="test",
                                                          standard_address=BASE)
        row = self.run_case({"spaces": [fx.suite(102, 1200, 1500)]}, address=UNIT)
        self.assertEqual(row["conclusion"], "不通过")
        self.assertEqual(row["address"], UNIT)
        pipeline.streetview.check_street_view.assert_not_called()
        self.lookup.assert_not_called()

    def test_standard_verification_handles_real_usps_format(self):
        self.assertTrue(standard_matches(UNIT, USPS))
        self.assertFalse(pipeline._different_building(UNIT.replace("Suite ", "#"), USPS))
        for wrong in (USPS.replace("BIRMINGHAM", "HOMEWOOD"), USPS.replace("35203", "35204")):
            self.assertTrue(pipeline._different_building(UNIT, wrong))
        for wrong in ("456 EXAMPLE ST", "123 OTHER ST"):
            self.assertFalse(standard_matches(UNIT, USPS.replace("123 EXAMPLE ST", wrong)))
        self.assertFalse(standard_matches(UNIT, USPS.replace("35203", "35204")))
        store.smarty_cache_put(store.listing_key(UNIT), "pass", USPS.replace("35203", "35204"))
        self.assertIsNone(smarty._cached_address(UNIT, store.listing_key(UNIT)))

    def test_missing_unit_does_not_invent_a_suite(self):
        pipeline.smarty.verify_address.return_value = dict(status="fail", message="Missing suite")
        row = self.run_case({"price": "$1250/MO", "area": "750"})
        self.assertEqual(row["conclusion"], "不通过")
        pipeline.smarty.api_mine_suites.assert_not_called()
        pipeline.smarty.web_mine_suites.assert_not_called()

    def test_confirmed_unit_and_contact_provenance(self):
        pipeline.smarty.verify_address.side_effect = [
            dict(status="pass", message="test", standard_address=BASE),
            dict(status="pass", message="test", standard_address=USPS)]
        profile = "https://www.commercialcafe.com/brokers/avery"
        def fetch(cand):
            self.assertEqual(pipeline.smarty.verify_address.call_count, 2)
            self.assertEqual(cand["profile_url"], profile)
            return dict(source="commercialcafe", listing_url=profile, agent="Avery Reed",
                        phone="205-555-0134", email="avery@example.org")
        with patch.object(pipeline.cross_lookup, "lookup_profile", side_effect=fetch) as lookup:
            row = self.run_case({"spaces": [fx.suite(102, 1200, 1500)]}, profile_url=profile)
        lookup.assert_called_once()
        self.lookup.assert_not_called()
        self.assertEqual(row["address"], USPS)
        self.assertEqual(row["quality"]["filled"], 7)
        self.assertEqual(row["quality"]["contacts"]["email"]["url"], profile)
        self.assertEqual(row["quality"]["address_status"], "套间已核验")

    def test_failed_supplement_cannot_overwrite_evidence(self):
        card = dict(address=UNIT, source="cbre", price="$1,100/MO", area="800",
                    agent="Avery Reed", phone="205-555-0134")
        evidence = Evidence(card)
        evidence.assess()
        self.lookup.side_effect = TimeoutError
        evidence.supplement({}, lambda: False)
        self.assertIn("未完成", evidence.attempts[0])
        self.assertEqual(card["phone"], "205-555-0134")
        self.assertIn("邮箱", evidence.snapshot()["missing"])

    def test_same_suite_fees_retained_only_for_matching_base(self):
        api = fx.suite(102, 800, 1600)
        detail = dict(fx.suite(102, 800, 1600), rate="$24/SF/YR", raw_price="$24/SF/YR + CAM $6/SF/YR")
        merged, = pipeline._merge_crexi_spaces([api], [dict(detail, name="1st Floor, Ste 102")])
        self.assertEqual(pipeline.assess_terms({}, merged)["known_monthly"], 2000)
        conflicts = []
        disputed, = pipeline._merge_crexi_spaces([api], [dict(detail, size="900")], conflicts)
        self.assertTrue(conflicts)
        self.assertIsNone(pipeline.assess_terms({}, disputed)["base_monthly"])

    def test_cache_failure_is_scoped_to_zip_and_suite(self):
        key = store.smarty_cache_key(UNIT)
        store.smarty_cache_put(key, "missing")
        for other in (UNIT.replace("35203", "35204"), UNIT.replace("102", "103"), BASE):
            self.assertIsNone(smarty._cached_address(other, store.smarty_cache_key(other)))
        self.assertEqual(smarty._cached_address(UNIT, key)["status"], "missing")

    def test_same_contact_alternate_phone_is_flagged_not_replaced(self):
        card = dict(agent="Avery Reed", phone="205-555-0190")
        evidence = Evidence(card)
        evidence.merge(dict(agent="Avery Reed", phone="205-555-0155"), "挂牌详情", external=False)
        self.assertEqual(card["phone"], "205-555-0190")
        self.assertIn("电话", evidence.contact_warnings[0])
