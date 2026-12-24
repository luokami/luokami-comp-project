from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
import unittest

from tests import test_listing_increment as fixtures
from server import store
from server.terms_quality import assess_terms


class CbreRecheck(unittest.TestCase):
    budget = (0, 5000)
    blocked = fixtures.IncrementTests.blocked
    insert = fixtures.IncrementTests.insert

    def setUp(self):
        fixtures.IncrementTests.setUp(self)
        self.card.update(source="cbre", price="", listing_url="https://www.cbre.com/properties/test")
        self.rid = self.insert(self.card)
        self.reject()

    def reject(self):
        store.update_record(self.rid, conclusion="不通过", notes="全部 7 个套间均未报价",
                            price_check=dict(monthly=[], budget=self.budget))

    def age(self, hours):
        with closing(store._con()) as db, db:
            db.execute("UPDATE records SET created_at=? WHERE id=?",
                       ((datetime.now() - timedelta(hours=hours)).isoformat(), self.rid))

    def test_retry_once_then_back_off(self):
        self.age(23)
        self.assertTrue(self.blocked(self.card))
        self.age(25)
        self.assertFalse(self.blocked(self.card))
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(self.insert, [self.card, self.card])), [0, self.rid])
        self.assertEqual(len(store.get_record(self.rid)["price_history"]), 1)
        self.reject()
        self.age(48)
        self.assertTrue(self.blocked(self.card))
        self.age(169)
        self.assertFalse(self.blocked(self.card))

    def test_identity_and_previous_result(self):
        self.age(192)
        for flag in ("blocked", "gone", "excluded", "shared_gallery", "spaces_incomplete", "term_conflicts"):
            self.assertTrue(self.blocked(dict(self.card, **{flag: True})))
        for change in (dict(identity_conflict=True), dict(source="loopnet"),
                       dict(listing_url=self.card["listing_url"]+"2"), dict(is_campus=True)):
            self.assertTrue(self.blocked(dict(self.card, **change)))
        for change in (dict(notes="已报价套间均不在预算内"), dict(notes="无法验证挂牌套间", step2="warn")):
            store.update_record(self.rid, **change)
            self.assertTrue(self.blocked(self.card))
        store.update_record(self.rid, step2="", notes="价格面议/未披露", reviewed=1)
        self.assertTrue(self.blocked(self.card))

    def test_quote_units(self):
        for rate in ("$2.70/MO", "$20.50/YR", "$2.70 per month", "$ 2.70/MO", "$2.70 USD/MO",
                     "$2.70/MO + CAM", "$2.75/MO（Ground Floor 12760 SF）"):
            cand = dict(source="cbre", price=rate, area="5506")
            self.assertFalse(assess_terms(cand)["base_monthly"])
            self.assertFalse(assess_terms(cand, dict(size="5506", rate=rate))["base_monthly"])
        for rate, expected in (("$2.70/SF/MO", 2700), ("$24/SF/YR", 2000), ("$3500/MO", 3500)):
            self.assertEqual(assess_terms(dict(source="cbre", price=rate, area="1000"))["base_monthly"], expected)
