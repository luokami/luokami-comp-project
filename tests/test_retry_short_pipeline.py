"""短街址从采集、详情失败到显式重试的离线回归。"""
import unittest
from unittest.mock import patch

import tests
from server import pipeline, record_retry, store
from tests import test_listing_pipeline as fixtures


class ShortListingRetryTests(unittest.TestCase):
    setUp = fixtures.ListingPipelineTests.setUp

    def run_task(self, params, url, detail):
        runner = pipeline.TaskRunner("offline-short", params)
        with patch.object(pipeline.loopnet, "fetch_broker_info", return_value=detail) as fetch:
            runner.run()
        logs = "\n".join(event.get("message", "") for event in runner.history)
        self.assertNotIn("Traceback", logs)
        self.assertNotIn("候选处理异常", logs)
        fetch.assert_called_once_with(url, _scheduled=True)
        return logs

    def failed_card(self, street, *, manual=False):
        url = f"https://www.loopnet.com/Listing/offline/{street.split()[0]}/"
        params = dict(city="Los Angeles", state="CA", source="loopnet", workers=1, target=1,
                      price_min=0, price_max=5000)
        page = dict(status="pass", message="offline", total_pages=1, page_ok=True,
                    candidates=[dict(source="loopnet", address=street, listing_url=url)])
        if manual:
            params["listing_urls"] = url
        with patch.object(pipeline.loopnet, "candidates_from_urls" if manual else "search_candidates",
                          return_value=page):
            logs = self.run_task(params, url, dict(status="fail", unverified_address=True))
        rid, = [r["id"] for r in store.list_records() if r["listing_url"] == url]
        row = store.get_record(rid)
        self.assertEqual(row["conclusion"], "待重试", logs)
        self.assertEqual(row["address"], street)
        self.assertEqual(row["quality"]["retry_context"]["search_scope"],
                         dict(city="Los Angeles", state="CA", source="loopnet", address=street, listing_url=url))
        self.assertEqual(record_retry.plan(row)["phase"], "listing")
        return row

    def retry(self, row, detail):
        params = record_retry.prepare(row)["params"]
        with patch.object(pipeline.loopnet, "search_candidates") as search:
            logs = self.run_task(params, row["listing_url"], detail)
        search.assert_not_called()
        after = store.get_record(row["id"])
        self.assertTrue(after["price_history"], logs)
        self.assertEqual(after["price_history"][-1]["address"], row["address"], logs)
        return after, logs

    def test_retry_adopts_real_detail_even_with_five_digit_house_number(self):
        row = self.failed_card("11336 Camarillo St")
        actual = "11336 Camarillo St, Los Angeles, CA 91602"
        after, logs = self.retry(row, dict(address=actual, use_type="Office", price="$1,500/MO", area="800"))
        self.assertEqual(after["address"], actual, logs)
        self.assertEqual(pipeline.smarty.verify_address.call_count, 1, logs)
        self.assertEqual(pipeline.smarty.verify_address.call_args.args[0], actual)

    def test_repeated_load_failure_preserves_short_address_and_retry(self):
        row = self.failed_card("6121 Santa Monica Blvd", manual=True)
        after, logs = self.retry(row, dict(status="fail", unverified_address=True))
        self.assertEqual((after["address"], after["conclusion"]), (row["address"], "待重试"), logs)
        self.assertTrue(record_retry.plan(after)["eligible"])
        pipeline.smarty.verify_address.assert_not_called()

    def test_wrong_street_city_or_suite_blocked_before_smarty(self):
        for short, actual in (
            ("6121 Santa Monica Blvd", "6121 Sunset Blvd, Los Angeles, CA 90038"),
            ("6340 Sunset Blvd", "6340 Sunset Blvd, Burbank, CA 91502"),
            ("8200 Beverly Blvd Ste 200", "8200 Beverly Blvd Ste 201, Los Angeles, CA 90048"),
        ):
            with self.subTest(detail=actual):
                row = self.failed_card(short)
                after, logs = self.retry(row, dict(address=actual, use_type="Office", price="$1,500/MO", area="800"))
                self.assertEqual((after["conclusion"], after["address"]), ("不通过", short), logs)
                pipeline.smarty.verify_address.assert_not_called()
