import unittest
from unittest.mock import patch

import tests
from server import pipeline, store
from server.source_recovery import SourceRecovery
from tests import test_source_outcomes as outcomes
from tests.test_denied_pipeline import _result, _success


class ContinuationTests(unittest.TestCase):
    setUp = outcomes.SourceOutcomeTests.setUp
    run_sources = outcomes.SourceOutcomeTests.run_sources

    def test_loopnet_bad_page_does_not_consume_page_or_stop_next(self):
        first = _result("warn", "地址未解析", parse_failed=True, skipped_count=4, total_pages=2)
        messages, calls = self.run_sources(loopnet=[first, _success("loopnet", 122)])
        self.assertEqual(calls["loopnet"], [1, 2])
        self.assertEqual(store.page_seen_set(outcomes._key("loopnet")), {2})
        self.assertIn("保留该页", str(messages))

    def test_loopnet_parse_errors_bounded(self):
        bad = _result("warn", "地址未解析", parse_failed=True, total_pages=12)
        _, calls = self.run_sources(loopnet=[bad] * 3)
        self.assertEqual(len(calls["loopnet"]), 3)
        self.assertFalse(store.page_seen_set(outcomes._key("loopnet")))

    def test_cafe_expands_only_on_matching_pagination(self):
        key = outcomes._key("commercialcafe")
        store.page_limit_set(key, 1)
        first = dict(_success("commercialcafe", 122), total_pages=89, page_visible_max=2)
        second = dict(_success("commercialcafe", 123), page_confirmed_last=2)
        _, calls = self.run_sources(commercialcafe=[first, second])
        self.assertEqual(calls["commercialcafe"], [1, 2])
        self.assertEqual(store.page_limit_get(key), 2)

    def test_cafe_weak_estimate_never_overrides_cache(self):
        key = outcomes._key("commercialcafe")
        store.page_limit_set(key, 1)
        _, calls = self.run_sources(commercialcafe=[dict(_success("commercialcafe", 122), total_pages=89)])
        self.assertEqual(calls["commercialcafe"], [1])
        self.assertEqual(store.page_limit_get(key), 1)

    def test_only_plain_denial_recovers_after_cooldown(self):
        for fields, recover in [({}, True), ({"requires_verification": True}, False),
                                ({"auth_required": True}, False), ({"retry_after": "9999"}, False)]:
            now = 0
            recovery = SourceRecovery(clock=lambda: now, delays=())
            denial = dict(blocked=True, http_status=403, **fields)
            list(recovery.read("commercialcafe", lambda: denial))
            now = 1799
            self.assertFalse(recovery.resume_for_city("commercialcafe"))
            now = 1800
            self.assertEqual(recovery.resume_for_city("commercialcafe"), recover)
            self.assertEqual(recovery.available("commercialcafe"), recover)

    def test_card_photo_enters_comparison_and_never_replaces_shared_gallery(self):
        with patch.object(pipeline.loopnet, "save_card_photo", return_value="card.jpg") as save:
            card = {"_loopnet_card": {"image": b"jpeg"}}
            for shared, paths in [(True, []), (False, ["a", "b", "c"])]:
                self.assertEqual(pipeline._loopnet_photos(card, "A", 1, paths, shared, print), paths)
            save.assert_not_called()
            photos = pipeline._loopnet_photos(card, "A", 1, ["detail.jpg"], False, lambda *a: None)
            self.assertEqual(photos, ["card.jpg", "detail.jpg"])
