"""增量候选仅使用临时库，核对读写两道去重和跨任务保留的标记。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import tests
from server import config, store


class IncrementTests(unittest.TestCase):
    budget = (0, 5000)

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=root, DB_PATH=root / "app.db",
                                         SHOTS_DIR=root / "screenshots"))
        store.init_db()
        self.card = dict(address="123 Main St, Los Angeles, CA 90012", area="1000", price="$6/SF/MO",
                         source="loopnet", listing_url="https://www.loopnet.com/Listing/test/12345/")

    def reject(self, rid, **kw):
        fields = dict(conclusion="不通过", notes="价格超区间", quality={},
                      price_check={"monthly": [6000], "budget": self.budget})
        store.update_record(rid, **{**fields, **kw})

    def blocked(self, card):
        return store.has_record_for_address(card["address"], card["listing_url"],
                                            budget=self.budget, increment=card)

    def insert(self, card):
        return store.insert_record(card, budget=self.budget, increment=card)

    def test_new_price_only_once_even_after_detail_overwrites_quality(self):
        rid = self.insert(self.card)
        self.reject(rid)
        self.assertTrue(self.blocked(dict(self.card, price="$6,000/MO")))
        changed = dict(self.card, price="$48/SF/YR")
        self.assertFalse(self.blocked(changed))
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(self.insert, [changed, changed])), [0, rid])
        self.reject(rid)
        self.assertTrue(self.blocked(changed))
        self.assertEqual(self.insert(changed), 0)
        snapshot, = store.get_record(rid)["price_history"]
        self.assertEqual(snapshot["quality"]["retry_context"]["listing_offers"], {"": 6000})

    def test_new_unit_but_not_order_or_missing_unit(self):
        a = dict(name="Suite 1", rate="$6000/MO", size="1000")
        b = dict(a, name="Suite 2")
        prior = dict(self.card, spaces=[a, b])
        rid = self.insert(prior)
        self.reject(rid)
        self.assertTrue(self.blocked(dict(prior, spaces=[b, a])))
        self.assertTrue(self.blocked(dict(prior, spaces=[a])))
        self.assertTrue(self.blocked(dict(prior, spaces=[a, dict(b,name="Suite 3",building_unverified=True)])))
        current = dict(prior, spaces=[a, b, dict(a, name="Suite 3")])
        self.assertFalse(self.blocked(current))
        self.assertEqual(self.insert(current), rid)
        self.reject(rid)
        self.assertTrue(self.blocked(current))

    def test_selected_suite_expands_to_multiple_on_same_building_card(self):
        from server.listing_quality import Evidence
        first = dict(name="Suite 1", rate="$6000/MO", size="1000")
        second = dict(first, name="Suite 2", rate="$1500/MO")
        prior = dict(self.card, spaces=[first])
        rid = self.insert(prior)
        evidence = Evidence(prior)
        evidence.assess(first)
        self.assertEqual(evidence.snapshot()["unit"], "1")
        self.reject(rid, quality=evidence.snapshot())
        self.assertTrue(self.blocked(dict(prior, spaces=[second])))
        self.assertTrue(self.blocked(dict(prior, spaces=[first, dict(second, building_unverified=True)])))
        current = dict(prior, spaces=[first, second])
        self.assertFalse(self.blocked(current))
        self.assertEqual(self.insert(current), rid)
        self.reject(rid, quality=evidence.snapshot())
        self.assertTrue(self.blocked(current))

    def test_explicit_street_suite_cannot_be_replaced_with_building(self):
        first = dict(name="Suite 1", rate="$6000/MO", size="1000")
        second = dict(first, name="Suite 2", rate="$1500/MO")
        prior = dict(self.card, address="123 Main St Suite 1, Los Angeles, CA 90012", spaces=[first])
        rid = self.insert(prior)
        self.reject(rid, quality={"unit":"1"})
        current = dict(self.card, spaces=[first, second])
        self.assertTrue(self.blocked(current))
        self.assertEqual(self.insert(current), 0)

    def test_unitless_unverified_and_different_identity_do_not_replace_history(self):
        rid = self.insert(self.card)
        self.reject(rid)
        for changes in ({"source":"cbre"}, {"listing_url": self.card["listing_url"]+"other"},
                        {"address":"123 Main St, Los Angeles, CA 90013"}, {"price_uncertain":True},
                        {"price":"$4/SF"}, {"price":"$2 - $5/SF/MO"}, {"area":""},
                        {"spaces_incomplete":True}, {"identity_conflict":True}):
            card = {**self.card, "price":"$4/SF/MO", **changes}
            with self.subTest(changes):
                self.assertTrue(self.blocked(card))
                self.assertEqual(self.insert(card), 0)

    def test_protected_decisions(self):
        rid = self.insert(self.card)
        card = dict(self.card, price="$4000/MO")
        for change in (dict(conclusion="通过"), dict(reviewed=1), dict(step2="fail"),
                       dict(conclusion="待人工"), dict(price_check={"manual":True})):
            self.reject(rid, **{"reviewed":0, "step2":"", **change})
            self.assertTrue(self.blocked(card))
            self.assertEqual(self.insert(card), 0)

    def test_existing_price_rejection_without_card_snapshot(self):
        rid = store.insert_record(self.card, budget=self.budget)
        self.reject(rid)
        self.assertTrue(self.blocked(self.card))
        changed = dict(self.card, price="$4000/MO")
        self.assertFalse(self.blocked(changed))
        self.assertEqual(self.insert(changed), rid)

    def test_technical_claim_requires_revalidation_and_cooldown_survives_updates(self):
        rid = self.insert(self.card)
        store.update_record(rid, conclusion="待重试", notes="网络异常")
        row, = store.technical_rows("Los Angeles", ["loopnet"], "2000", "2100")
        with patch("server.recovery.technical_eligible", return_value=False):
            self.assertFalse(store.claim_recovery(row, set(), self.budget, mode="technical"))
        with patch("server.recovery.technical_eligible", return_value=True):
            self.assertFalse(store.claim_recovery(row, set(), self.budget, mode="technical", explicit=True))
            self.assertTrue(store.claim_recovery(row, set(), self.budget, mode="technical"))
        store.update_record(rid, quality={}, conclusion="待重试", notes="网络异常")
        self.assertTrue(store.get_record(rid)["quality"]["retry_context"]["technical_retry_at"])
        self.assertTrue(self.blocked(self.card))
