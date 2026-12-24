"""CBRE 套间的地址、租金和证据必须对应同一间。"""
import unittest

from tests import test_cbre_pipeline as fixture
from server import pipeline, store


MISSING = dict(status="fail", message="地址有效但缺房间号（N1），missing secondary", screenshot="")
PASS = dict(status="pass", message="双绿", screenshot="smarty_ok.png")
TERMS = (fixture._RENT + "\nSuite 202\n1,500 sqft\nLease Rate\n$1,800/MO"
         "\nSuite 303\n1,700 sqft\nLease Rate\n$2,100/MO")


class CbreAlternates(unittest.TestCase):
    setUp = fixture.CbrePipelineTests.setUp
    new_page = fixture.CbrePipelineTests.new_page
    run_city = fixture.CbrePipelineTests.run_city
    run_local = fixture.CbrePipelineTests.run_local

    def run_case(self, *answers, terms=TERMS):
        pipeline.smarty.verify_address.side_effect = [MISSING, *answers]
        row = self.run_local(fixture.detail(terms))
        return store.get_record(row["id"])

    def test_second_has_own_rent_and_verification(self):
        row = self.run_case(MISSING, PASS)
        calls = pipeline.smarty.verify_address.call_args_list
        self.assertEqual(len(calls), 3, row["notes"])
        self.assertIn("Ste 202", calls[1].args[0])
        self.assertIn("Ste 101", calls[2].args[0])
        self.assertEqual(row["conclusion"], "通过", row["notes"])
        self.assertEqual(row["area"], "800")
        self.assertIn("1250", row["price"].replace(",", ""))
        self.assertIn("101", row["address"])
        self.assertEqual(row["quality"]["terms"]["base_monthly"], 1250)
        self.assertEqual(row["quality"]["unit"], "101")
        self.assertEqual([s.get("unit") for s in row["quality"]["smarty_checks"][-2:]], ["202", "101"])
        self.assertIn("101", str(pipeline.streetview.check_street_view.call_args))
        self.assertEqual(self.details, [fixture._LOCAL])

    def test_no_over_budget_fallback(self):
        row = self.run_case(MISSING, MISSING)
        self.assertEqual(row["conclusion"], "不通过")
        self.assertIn("预算内备选", row["notes"])
        self.assertEqual(pipeline.smarty.verify_address.call_count, 3)
        pipeline.streetview.check_street_view.assert_not_called()

    def test_six_independent_options_stop_at_first_verified_suite(self):
        terms = "\n".join(f"Suite {n}\n{800+n} sqft\nLease Rate\n${900+n}/MO"
                          for n in range(101, 107))
        row = self.run_case(MISSING, MISSING, PASS, terms=terms)
        self.assertEqual(row["conclusion"], "通过")
        self.assertEqual(row["quality"]["unit"], "104")
        self.assertEqual(row["quality"]["terms"]["base_monthly"], 1004)
        self.assertEqual(row["area"], "904")
        self.assertEqual(pipeline.smarty.verify_address.call_count, 4)
        self.assertEqual(self.details, [fixture._LOCAL])

    def test_invalid_result_does_not_authorize_other_suite(self):
        row = self.run_case(dict(status="fail", message="街道后缀发生变化", screenshot=""))
        self.assertEqual(row["conclusion"], "不通过")
        self.assertEqual(pipeline.smarty.verify_address.call_count, 2)

    def test_no_retry_of_technical_failure(self):
        row = self.run_case(dict(status="suspect", message="暂不可用", screenshot=""))
        self.assertEqual(row["conclusion"], "待重试")
        self.assertEqual(pipeline.smarty.verify_address.call_count, 2)

    def test_no_other_unit_after_conflict(self):
        row = self.run_case(dict(PASS, standard_address="123 Example St Ste 101, Birmingham, AL 35203"))
        self.assertEqual(row["conclusion"], "不通过")
        self.assertEqual(pipeline.smarty.verify_address.call_count, 2)

    def test_pinned_suite_is_not_replaced(self):
        street = "123 Example St Ste 202"
        self.cards[1] = [fixture.card(street=street)]
        pipeline.smarty.verify_address.side_effect = [MISSING]
        row = self.run_local(fixture.detail(TERMS, street=street))
        self.assertEqual(row["conclusion"], "不通过")
        self.assertEqual(pipeline.smarty.verify_address.call_count, 1)

    def test_quota_during_alternate_stops(self):
        terms = TERMS + "\nSuite 404\n750 sqft\nLease Rate\n$900/MO"
        row = self.run_case(MISSING, dict(status="quota", message="额度不足", screenshot=""), terms=terms)
        self.assertEqual(row["conclusion"], "待重试")
        self.assertEqual(row["quality"]["unit"], "101")
        self.assertEqual(pipeline.smarty.verify_address.call_count, 3)
        pipeline.streetview.check_street_view.assert_not_called()
