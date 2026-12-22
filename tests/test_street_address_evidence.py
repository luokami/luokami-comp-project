import unittest
from unittest.mock import patch
import tests
from server import pipeline, deepseek_client as ai
from server.steps import streetview


class AddressEvidenceTests(unittest.TestCase):
    def test_office_visual_proof_requires_originals_and_no_conflicting_or_shared_evidence(self):
        good = {"terms": {"office_status": "review", "office_visual_verified": True}}
        self.assertTrue(pipeline._street_office_verified(good, ["original.jpg"]))
        self.assertFalse(pipeline._street_office_verified(good, []))
        for key in ("conflicts", "shared_gallery", "building_source"):
            self.assertFalse(pipeline._street_office_verified(dict(good, **{key: True}), ["original.jpg"]))
        self.assertFalse(pipeline._street_office_verified(
            {"terms": dict(good["terms"], office_status="exclude")}, ["original.jpg"]))

    def compare(self, visible="1425", use="unknown", checks=None):
        original = {"conclusion": "suspect", "source_exteriors": [], "listing_use": use,
                    "reason": "仅有室内图", "visible_number": ""}
        if checks is not None:
            original["view_checks"] = checks
        def pick(shots, **kw):
            kw["details"].update(visible_number=visible, best=[1],
                                 business={"view": 1, "scope": "target"})
            return [1] if visible == "1425" else []
        shots = ["street.png", "clear.png"] if checks is not None else ["street.png"]
        with patch.object(streetview, "read_with_recovery", return_value=shots), \
                patch.object(streetview, "dedupe_photos", side_effect=lambda x, **kw: x), \
                patch.object(ai, "compare_images", return_value=original), \
                patch.object(ai, "pick_best_streetviews", side_effect=pick) as choose, \
                patch.object(streetview, "_select_views",
                             side_effect=lambda shots, picked: (
                                 [p for i, p in enumerate(shots, 1) if i in picked],
                                 [p for i, p in enumerate(shots, 1) if i not in picked])):
            result = streetview.check_street_view("1425 W 7th St, Los Angeles, CA",
                         photos=["original.jpg"], office_verified=True)
        self.choose_arguments = choose.call_args
        return result, choose.call_count

    def test_visible_address_supplements_interior_photo_and_preserves_first_comparison(self):
        result, count = self.compare()
        self.assertEqual(count, 1)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["detail"]["verification_method"], "visible_address")
        self.assertEqual(result["detail"]["listing_comparison"]["reason"], "仅有室内图")

    def test_mismatched_address_is_kept_as_conflict(self):
        result, count = self.compare("1427")
        self.assertEqual(count, 1)
        self.assertNotEqual(result["status"], "pass")
        self.assertTrue(pipeline._street_conflict("1425 W 7th St", result))

    def test_non_office_evidence_does_not_trigger_address_override(self):
        result, count = self.compare(use="non_office")
        self.assertEqual(count, 0)
        self.assertNotEqual(result["status"], "pass")

    def test_completely_blocked_views_cannot_be_promoted_by_address_picker(self):
        result, count = self.compare(checks=[
            {"view": 1, "scene": "blocked"}, {"view": 2, "scene": "road"}])
        self.assertEqual(count, 0)
        self.assertEqual(result["status"], "suspect")

    def test_clear_second_view_keeps_original_number_in_selection_and_business(self):
        result, count = self.compare(checks=[
            {"view": 1, "scene": "blocked"}, {"view": 2, "scene": "facade"}])
        self.assertEqual(count, 1)
        self.assertEqual(self.choose_arguments.args[0], ["clear.png"])
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["detail"]["valid_views"], [2])
        self.assertEqual(result["detail"]["business"]["view"], 2)

    def test_conflicting_number_is_not_sent_to_address_picker(self):
        result, count = self.compare(checks=[
            {"view": 1, "scene": "facade", "number": "999"},
            {"view": 2, "scene": "facade", "number": ""}])
        self.assertEqual(count, 1)
        self.assertEqual(self.choose_arguments.args[0], ["clear.png"])
        self.assertEqual(result["detail"]["valid_views"], [2])
