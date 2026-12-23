import json
import unittest
from unittest.mock import patch

from server import deepseek_client as ai
from server.steps import business_check


class BuildingLockTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(ai.config, "DEEPSEEK_API_KEY", "offline"))
        self.enterContext(patch.object(ai, "_comparison_photo", return_value="fake"))
        self.rows = [dict(photo=1, number="4689", position="左", plate_location="门上", facade="蓝色"),
                     dict(photo=1, number="4685", position="右", plate_location="横梁", facade="红格栅")]
        self.read = self.enterContext(patch.object(ai, "_read_buildings", return_value=self.rows))
        self.chat = self.enterContext(patch.object(ai, "_chat_content"))
        self.initial = dict(multi_building=True, conclusion="pass", best_view=1)
        binding = dict(target_photo=1, target_position="右", view=1)
        self.check = dict(binding, scene="facade", source=[1], feature="红格栅与蓝色嵌块", number="")
        self.biz = dict(binding, scope="target", ground_storefront="unknown")
        self.result = dict(conclusion="pass", valid_views=[1], best_view=1, source_exteriors=[1],
                           matched_features=["红格栅与蓝色嵌块"], business=self.biz,
                           source_checks=[dict(photo=1, scene="facade", subject="红楼")],
                           view_checks=[self.check])

    def compare(self, **kwargs):
        self.chat.side_effect = [json.dumps(x) for x in (self.initial, self.result)]
        return ai.compare_images(["view"], ["original"], "4685 Convoy St", **kwargs)

    def test_correct_building_and_uncertain_shop(self):
        r = self.compare()
        self.assertEqual(r["target_building"], self.rows[1])
        self.assertEqual(r["valid_views"], [1])
        self.assertEqual(business_check.assess("", r)["ground_storefront"], "unknown")

    def test_ambiguous_or_missing_number(self):
        for number in ("", "4689", "4685"):
            self.rows[1]["number"] = number
            if number == "4685":
                self.rows[0]["number"] = number
            self.assertEqual(self.compare()["conclusion"], "suspect")
        self.assertEqual(self.chat.call_count, 3)

    def test_neighbor_view(self):
        self.check["target_position"] = "左"
        self.assertEqual(self.compare()["valid_views"], [])

    def test_neighbor_business(self):
        self.biz.update(target_position="左", ground_storefront="present")
        self.assertEqual(self.compare()["conclusion"], "suspect")
        self.biz.update(target_position="右", view=2)
        self.assertEqual(self.compare()["valid_views"], [])

    def test_shared_gallery_still_needs_plate(self):
        self.assertEqual(self.compare(shared_gallery=True)["conclusion"], "suspect")
        self.assertNotIn("4685", self.chat.call_args.args[0][0]["text"])

    def test_two_numbers_trigger_without_flag(self):
        self.initial = dict(source_numbers=["4689", "4685"])
        self.assertEqual(self.compare()["target_building"]["number"], "4685")

    def test_conflicting_street_number(self):
        self.initial["visible_number"] = "4689"
        self.assertEqual(self.compare()["conclusion"], "suspect")
        self.assertEqual(self.chat.call_count, 1)
