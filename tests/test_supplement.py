"""离线补证回归。模拟同套间观察记录，禁止访问真实服务和数据库。"""
import unittest
from unittest.mock import Mock, patch

import tests
from server.listing_quality import Evidence, Observations
from server.supplement import supplement_terms

BASE = "123 Example St, Birmingham, AL 35203"
UNIT = "123 Example St Suite 101, Birmingham, AL 35203"
TARGET = dict(source="commercialcafe", address=UNIT, use_type="Commercial",
              listing_url="https://www.commercialcafe.com/lease/123", price="$1200/MO", area="800")
PEER = dict(TARGET, source="crexi", use_type="Office",
            listing_url="https://www.crexi.com/lease/123")
SPACE = dict(name="Suite 101", size="800", monthly=1200, rate="$18/SF/YR", use_type="Office")


class SupplementTests(unittest.TestCase):
    def setUp(self):
        self.history = self.enterContext(patch("server.supplement.store.matching_listing_records", return_value=[]))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network")))
        self.obs = Observations()
        self.card = TARGET.copy()

    def check(self, spaces=None, **kw):
        self.ev = Evidence(self.card)
        return supplement_terms(self.card, spaces or [], self.ev, self.obs, 4, **kw)

    def test_current_confirmed_use_and_origin(self):
        self.obs.observe(dict(PEER, address=BASE, spaces=[SPACE, dict(SPACE, name="Suite 202")]), "crexi")
        self.check()
        self.assertEqual(self.card["use_type"], "Office")
        proof = self.ev.snapshot()["supplements"][0]
        self.assertEqual((proof["unit"], proof["accepted"]["url"]), ("101", PEER["listing_url"]))

    def test_no_external_quote_or_area_borrowing(self):
        self.obs.observe(PEER, "crexi")
        for k in ("price", "area"):
            self.card = dict(TARGET, **{k:""})
            self.check()
            self.assertFalse(self.card[k])
            self.assertNotIn("accepted", self.ev.supplements[0])

    def test_fresh_original_detail_quote_stays_together(self):
        self.card.update(price="", area="")
        fetch = Mock(return_value=dict(address=BASE, spaces=[SPACE, dict(SPACE, name="Suite 102", rate="$3500/MO", monthly=3500)]))
        self.check(fetch_detail=fetch)
        self.assertEqual((self.card["price"],self.card["area"]),("$18/SF/YR", "800"))
        fetch.assert_called_once()
        self.assertEqual(self.ev.supplements[0]["accepted"]["url"], TARGET["listing_url"])

    def test_wrong_unit_building_or_conflicting_terms(self):
        for fields in (dict(address=BASE), dict(address=UNIT.replace("101", "102")),
                       dict(address=UNIT.replace("35203", "35204")), dict(area="799"),
                       dict(price="$1500/MO"), dict(use_type="Retail"), dict(available_date="leased"),
                       dict(listing_url="https://crexi.com.other.example/lease/123"),
                       dict(spaces=[SPACE, SPACE]), dict(spaces=[dict(SPACE, building_unverified=True)])):
            with self.subTest(fields=fields):
                self.obs = Observations()
                self.obs.observe(dict(PEER, **fields), "crexi")
                self.check()
                self.assertEqual(self.card, TARGET)

    def test_historical_match_cannot_authorize_use(self):
        self.history.return_value = [dict(PEER, id=2)]
        self.check()
        self.assertEqual(self.card, TARGET)
        self.assertEqual(self.ev.supplements[0]["historical_ids"], [2])

    def test_same_source_ambiguity_and_missing_guards(self):
        for detail in (dict(address=BASE, spaces=[SPACE, SPACE]),
                       dict(address=BASE, spaces=[dict(SPACE, name="Suite 202")]),
                       dict(address=BASE, spaces=[dict(SPACE, price_uncertain=True)]),
                       dict(address=BASE, spaces=[dict(SPACE, size="1000")]),
                       dict(address=UNIT, price="$1200/MO", area="800", source="loopnet", use_type="Office")):
            self.card = dict(TARGET, price="")
            self.check(detail=detail)
            self.assertFalse(self.card["price"])

    def test_no_mixed_use_relabeling_or_cross_suite_copy(self):
        self.obs.observe(PEER, "crexi")
        for fields in [dict(use_type="Retail / Office"),dict(use_type="Medical"),
                       dict(is_campus=True), dict(spaces_incomplete=True), dict(address=BASE)]:
            self.card = dict(TARGET, **fields)
            self.check()
            self.assertEqual(self.card, dict(TARGET, **fields))

    def test_stop_or_unavailable(self):
        fetch = Mock(side_effect=TimeoutError)
        self.check(fetch_detail=fetch, stopped=lambda: True)
        fetch.assert_not_called()
        self.check(fetch_detail=fetch)
        self.assertEqual(self.card, TARGET)
        self.assertIn("未完成", self.ev.attempts[0])

    def test_only_selected_suite_row_is_changed(self):
        self.card["address"] = BASE
        missing = dict(SPACE, rate="", monthly=None)
        other = dict(missing, name="Suite 202")
        fetch = Mock(return_value=dict(address=BASE, spaces=[SPACE]))
        result = self.check([missing, other], fetch_detail=fetch)
        self.assertEqual(result[0]["monthly"], 1200)
        self.assertEqual(result[1], other)
        self.assertIsNone(missing["monthly"])
        fetch.assert_called_once()

    def test_disputed_peer_blocks_relabeling(self):
        self.obs.observe(PEER, "crexi")
        self.obs.observe(dict(PEER, price="$1300/MO", listing_url="https://cityfeet.com/unit"), "cityfeet")
        self.check()
        self.assertEqual(self.card, TARGET)
        self.assertTrue(self.ev.supplements[0]["disputed"])

    def test_different_or_mixed_original_not_overridden_by_matching_peer(self):
        self.obs.observe(PEER, "crexi")
        for change in (dict(address=UNIT.replace("101", "103")),
                       dict(address=UNIT.replace("123", "456")), dict(use_type="Retail / Office")):
            self.check(detail=dict(TARGET, **change))
            self.assertEqual(self.card, TARGET)

    def test_wait_only_on_missing_evidence_and_respect_stop(self):
        ready = Mock()
        ready.wait.return_value = False
        self.card["use_type"] = "Office"
        self.check(round_ready=ready)
        ready.wait.assert_not_called()
        self.card = TARGET.copy()
        self.check(round_ready=ready, stopped=lambda: ready.wait.called)
        ready.wait.assert_called_once_with(0.2)
        self.history.assert_not_called()
        self.assertEqual(self.card, TARGET)

    def test_incomplete_adverse_evidence_blocks_promotion(self):
        for fields in (dict(use_type="Retail", price=""), dict(lease_status="Leased"),
                       dict(available_date="Leased"), dict(use_type="Medical Office", area="")):
            for source in ("detail", "peer"):
                with self.subTest(fields=fields, source=source):
                    self.obs = Observations()
                    self.obs.observe(PEER, "crexi")
                    adverse = dict(TARGET, **fields)
                    if source == "peer":
                        self.obs.observe(dict(adverse, listing_url="https://cityfeet.com/unit"), "cityfeet")
                        adverse = None
                    self.check(detail=adverse)
                    self.assertEqual(self.card, TARGET)
                    self.assertTrue(self.ev.supplements[0]["disputed"])

    def test_unpriced_conflict_applies_only_to_named_suite(self):
        self.obs.observe(PEER, "crexi")
        medical = dict(name="Suite 202", use_type="Medical Office")
        self.check(detail=dict(address=BASE, spaces=[medical,dict(medical,name="Suite 101")]))
        self.assertEqual(self.card, TARGET)
        self.assertTrue(self.ev.supplements[0]["disputed"])
        self.check(detail=dict(address=BASE, spaces=[medical]))
        self.assertEqual(self.card["use_type"], "Office")
