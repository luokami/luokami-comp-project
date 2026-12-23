"""单张街景高置信例外。使用临时本地图片，不调用模型或正式库。"""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

import tests
from server import config, deepseek_client as vision, photo_policy as policy


class ConfidentPhotoTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(config, "SHOTS_DIR", root))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline")))
        self.path = str(root / "r12_photo_sv_ok_34_-118_87_pano_101.png")
        Image.effect_noise((400, 300), 30).convert("RGB").save(self.path)
        self.check = dict(view=2, scene="facade", confidence=.95, feature="arched stone entry", source=[1])
        self.detail = dict(conclusion="pass", matched_views=[2], view_files={"2": self.path},
                           view_checks=[self.check], source_exteriors=[1])
        self.street = dict(status="pass", detail=self.detail)
        self.record = dict(id=12, address="123 Main St, Austin, TX 78701", listing_url="https://example.org/12")
        self.evidence = dict(self.record, street=self.street)
        self.record.update(conclusion="核查中", screenshots=[self.path], quality=dict(verification=self.evidence))

    def test_one_usable_matching_view_is_enough_at_threshold(self):
        before = deepcopy(self.record)
        self.assertEqual(policy.confident_views(self.detail), {2})
        self.assertEqual(policy.high_confidence_photo(self.record), self.path)
        self.assertEqual(self.record, before)

    def test_group_business_or_other_angle_scores_do_not_qualify(self):
        self.detail.update(confidence=1, business=dict(confidence=1))
        self.detail["view_checks"].append(dict(self.check, view=3, confidence=1))
        with patch.object(policy, "approval_photos") as read:
            for score in (None, True, "0.99", .94999, 1.01, float("nan")):
                self.check.update(confidence=score)
                self.assertFalse(policy.high_confidence_photo(self.record))
            self.check.pop("confidence")
            self.assertFalse(policy.high_confidence_photo(self.record))
            read.assert_not_called()

    def test_reject_ambiguous_mapping_and_other_file(self):
        self.detail["view_checks"].append(dict(self.check))
        self.assertFalse(policy.high_confidence_photo(self.record))
        self.detail["view_checks"].pop()
        for files in ({"1": self.path}, {"2": self.path, "1": self.path}, {"2": "missing.jpg"}):
            self.detail.update(view_files=files)
            self.assertFalse(policy.high_confidence_photo(self.record))

    def test_bound_to_record_and_address(self):
        for obj, wrong in [(self.record, dict(id=11)), (self.evidence, dict(address="121 Main St")),
                (self.evidence, dict(listing_url="x")), (self.street, dict(status="suspect")),
                (self.detail, dict(conclusion="suspect")), (self.detail, dict(visible_number="124")),
                (self.detail, dict(source_numbers=["122"])), (self.check, dict(number="120")),
                (self.check, dict(scene="road")), (self.check, dict(feature="")),
                (self.detail, dict(listing_use="non_office")), (self.record["quality"], dict(conflicts=["x"]))]:
            with self.subTest(wrong=wrong), patch.dict(obj, wrong):
                self.assertFalse(policy.high_confidence_photo(self.record))

    def test_missing_original_and_shared_gallery_require_this_views_plate(self):
        for shared, source in ((True, [1]), (False, [])):
            self.record["quality"].update(shared_gallery=shared)
            self.check.update(source=source, number="", plate_location="")
            self.detail["visible_number"] = "123"
            self.assertFalse(policy.high_confidence_photo(self.record))
            self.check.update(number="123")
            self.assertFalse(policy.high_confidence_photo(self.record))
            self.check.update(plate_location="above front entrance")
            self.assertEqual(policy.high_confidence_photo(self.record), self.path)

    def test_unusable_and_user_excluded_files_are_not_evidence(self):
        with patch.dict(self.record["quality"], dict(street_export={Path(self.path).name: False})):
            self.assertFalse(policy.high_confidence_photo(self.record))
        Path(self.path).write_bytes(b"not an image")
        self.assertFalse(policy.high_confidence_photo(self.record))
        Path(self.path).unlink()
        self.assertFalse(policy.high_confidence_photo(self.record))

    def test_display_only_prompt_cannot_invent_listing_photo_evidence(self):
        reply = '{"best":[1],"view_checks":[{"view":1,"source":[1],"confidence":1}]}'
        details = {}
        with patch.object(config, "DEEPSEEK_API_KEY", "offline"), patch.object(
                vision, "_chat_content", return_value=reply):
            self.assertEqual(vision.pick_best_streetviews([self.path], details=details), [1])
        self.assertNotIn("source", details["view_checks"][0])

    def test_prompts_request_independent_scores(self):
        for prompt in (vision._PROMPT, vision._PICK_VIEW_PROMPT):
            self.assertIn('"confidence"', prompt.partition('"view_checks":')[2].split("}")[0])
