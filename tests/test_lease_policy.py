"""七源共用的报价、用途、时间及选择性详情回归。只用临时 SQLite。"""
from datetime import date
import unittest
from unittest.mock import patch

from tests import test_listing_pipeline as fx
from server import pipeline
from server.lease_policy import availability, office_use
from server.steps import crexi, loopnet
from server.terms_quality import assess_terms


class LeaseTests(unittest.TestCase):
    def test_availability(self):
        for status, texts in {
            "now": ["Now", "Immediate", "Available Immediately", "12/17/2026"],
            "future": ["Jun 2027", "Jan 1, 2027", "January 1, 2027", "30 Days", "Q2 2027", "2027-01-01"],
            "unknown": ["", "Available", "By appointment", "Dec 2026", "2026-02-28", "********"],
        }.items():
            for text in texts:
                self.assertEqual(availability(text, date(2026, 12, 17)), status, text)
        self.assertEqual(assess_terms({"available_date": "Now"}, {})["availability"], "unknown")

    def test_explicit_spec_suite_and_time_boundaries(self):
        for name in ("5th Floor Ste 500 - Spec", "21st Floor Ste 500- Spec Suite"):
            self.assertEqual(pipeline.space_unit({"name": name}), "500")
        self.assertFalse(pipeline.space_unit({"name": "Ste 500-600"}))
        self.assertEqual(availability(crexi._availability("Available Date: Immediate")), "now")
        self.assertEqual(availability(crexi._availability("Available Within 60 days")), "future")

    def test_repeated_explicit_rent_labels(self):
        base = "Suite 101\n$24/SF/YR\n1,000 SqFt\n"
        for suffix in ("Lease Rate\n$50/SF/YR", "Total Monthly Rent\n$2000\nTotal Monthly Rent: $3000"):
            space, = crexi._spaces_from_rows([base + suffix])
            self.assertTrue(space["term_conflicts"])
            self.assertIsNone(assess_terms({}, space)["base_monthly"])
        same, = crexi._spaces_from_rows([base + "Lease Rate\n$24/SF/YR"])
        self.assertEqual(assess_terms({}, same)["base_monthly"], 2000)

    def test_use_fields(self):
        for label in ("Dedicated Desk - Coworking", "Virtual Office", "Restaurant", "Industrial, Land",
                      "Flex, Warehouse", "Retail", "Coworking Spaces"):
            self.assertEqual(office_use(label), "exclude", label)
        for label in ("Office Condo", "Private Office", "General Office", "Medical Office"):
            self.assertEqual(office_use(label), "office", label)
        self.assertEqual(office_use("Office, Retail"), "review")
        self.assertEqual(office_use("Flex"), "review")

    def test_dollar_rounding_and_independent_area_evidence(self):
        self.assertEqual(assess_terms(dict(price="$11,443.625/MO", area="20"))["base_monthly"], 11443.63)
        s = fx.suite(1, 1100, 700)
        self.assertIsNone(assess_terms({"building_sf": "1,000 SF"}, s)["base_monthly"])
        self.assertEqual(assess_terms({"area": "500"}, s)["base_monthly"], 700)

    def test_anonymous_crexi_api_matches_by_sole_area_and_rounding(self):
        old = dict(name="套间 1", rate="$1.9167/SF/MO", size="1930", monthly=3699.23)
        new = fx.suite("F", 1930, 3699.17, rate="$23/SF/YR", available_date="Jan 2027")
        merged, = pipeline._merge_crexi_spaces([old], [new], [])
        self.assertEqual((merged["name"], merged["monthly"], merged["available_date"]),
                         ("Suite F", 3699.17, "Jan 2027"))
        for listing in ([old], [old, dict(old, name="套间 2")]):
            merged = pipeline._merge_crexi_spaces(listing, [dict(new, term_conflicts=["矛盾"])], [])
            self.assertFalse(any(assess_terms({}, s)["base_monthly"] for s in merged))

    def test_total_is_not_base(self):
        old = fx.suite(20, 1000, 2500)
        new = fx.suite(20, 1000, 2000, rate="$24/SF/YR", quoted_total_monthly=2500, total_rate="$30/SF/YR")
        for item, expected in [(new, 2000), (dict(new, rate="", monthly=None), None)]:
            merged, = pipeline._merge_crexi_spaces([old], [item], [])
            self.assertEqual(assess_terms({}, merged)["base_monthly"], expected)
            self.assertEqual(merged["quoted_total_monthly"], 2500)

    def test_prefer_complete_same_round_never_swaps_units(self):
        a = dict(source="loopnet", address="123 Example St, Atlanta, GA 30303")
        b = dict(a, source="cityfeet")
        other = dict(b, address="123 Example St Ste 4, Atlanta, GA 30303")
        self.assertEqual(list(pipeline._prefer_complete_cards([[a], [b, other]])), [b, other])
        c = dict(a, source="commercialcafe")
        d = dict(b, source="commercialsearch")
        self.assertEqual(list(pipeline._prefer_complete_cards([[c], [d]])), [d])
        a["spaces"] = [fx.suite(4, 900, 900)]
        self.assertEqual(list(pipeline._prefer_complete_cards([[a], [b]])), [a])

    def test_loopnet_no_unnecessary_navigation_or_retry_after_denial(self):
        card = dict(area="800", use_type="Office", agent="Avery Reed", phone="555", email="a@example.org")
        self.assertFalse(pipeline._loopnet_detail_needed(card, "pass"))
        self.assertTrue(pipeline._loopnet_detail_needed(card, "over"))
        self.assertFalse(pipeline._loopnet_detail_needed(dict(card, detail_loaded=True), "unknown"))
        self.assertFalse(pipeline._loopnet_detail_needed(dict(card, use_type="Industrial"), "unknown"))
        runner = pipeline.TaskRunner("offline", {})
        with patch.object(loopnet, "fetch_broker_info", return_value={"blocked": True}) as fetch:
            for url in ("one", "two"):
                self.assertTrue(runner._loopnet_detail(url)["blocked"])
            fetch.assert_called_once_with("one")

    def test_loopnet_rate_and_cam_with_missing_use_cell(self):
        rows = loopnet._table_spaces(["Space\tSize\tRental Rate\tSpace Use",
                                     "Suite 12\t800 SF\t$24/SF/YR + CAM $6/SF/YR"], "123 Example St")
        self.assertEqual(rows[0]["monthly"], 1600)
        self.assertEqual(assess_terms({}, rows[0])["known_monthly"], 2000)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        fx.ListingPipelineTests.setUp(self)

    run_listing = fx.ListingPipelineTests.run_listing

    def test_choose_office_and_keep_each_date(self):
        row = self.run_listing("cityfeet", dict(use_type="Retail, Office", contact_form=True, spaces=[
            fx.suite(1, 1500, 900, use_type="Restaurant", available_date="Now"),
            fx.suite(2, 800, 1100, use_type="Office", available_date="30 Days"),
            fx.suite(3, 1800, 1200, use_type="Office", building_sf=1200)]))
        q = row["quality"]
        self.assertEqual((row["conclusion"], q["unit"], q["availability"]), ("通过", "2", "future"))
        self.assertEqual([s["availability"] for s in q["spaces"]], ["now", "future", "unknown"])
        self.assertEqual(q["contact_channels"], ["询盘表单"])
        self.assertFalse(row["phone"] or row["email"])

    def test_explicit_virtual_office_stops_before_checks(self):
        row = self.run_listing("officespace", dict(use_type="Virtual Office", price="$800/MO", area="1000"))
        self.assertEqual(row["conclusion"], "不通过")
        pipeline.smarty.verify_address.assert_not_called()

    def test_incomplete_does_not_prove_over_budget(self):
        row = self.run_listing("loopnet", dict(spaces=[fx.suite(1, 3000, 5000)], spaces_incomplete=True))
        self.assertEqual(row["conclusion"], "待核查")
        self.assertTrue(row["quality"]["spaces_incomplete"])

    def test_already_leased_is_not_unknown(self):
        space, = crexi._spaces_from_rows(["Suite 1\n$24/SF/YR\n800 SqFt\nStatus\nLeased"])
        self.assertEqual(assess_terms({}, space)["availability"], "unavailable")
        row = self.run_listing("loopnet", dict(spaces=[fx.suite(1, 800, 1200, available_date="Leased")]))
        self.assertEqual(row["conclusion"], "不通过")
        self.assertEqual(row["quality"]["availability"], "unavailable")
        pipeline.smarty.verify_address.assert_not_called()

    def test_no_implicit_loopnet_photo_navigation(self):
        self.run_listing("loopnet", dict(spaces=[fx.suite(1, 800, 1200, use_type="Office")]))
        pipeline.streetview.grab_listing_photos.assert_not_called()
        self.assertEqual(pipeline.streetview.check_street_view.call_args.args[1], "")

    def test_contradictory_detail_blocks_anonymous_api_quote(self):
        row = self.run_listing("crexi", dict(spaces=[fx.suite(1, 1200, None, term_conflicts=["报价冲突"])]),
                               spaces=[dict(name="套间 1", size="1200", monthly=850)])
        self.assertEqual(row["conclusion"], "待核查")
        self.assertIn("报价冲突", row["quality"]["conflicts"])
        pipeline.smarty.verify_address.assert_not_called()
