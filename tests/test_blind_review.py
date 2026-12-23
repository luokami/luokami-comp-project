import unittest
from unittest.mock import patch

from fastapi import HTTPException
from server import blind_review as review


class BlindReviewTests(unittest.TestCase):
    row = dict(address="210 Main St", quality={}, conclusion="待人工",
               screenshots=[], created_at="today", listing_url="listing")

    def compare(self, second, **extra):
        results = [dict(conclusion="pass", valid_views=[1]),
                   dict(conclusion="pass", valid_views=[second], **extra)]
        with patch.object(review.deepseek_client, "compare_images", side_effect=results) as ai:
            result = review._compare(self.row, ["a.png", "b.png", "c.png"], ["listing.jpg"])
        self.assertEqual([c.kwargs["blind"] for c in ai.call_args_list], [False, True])
        self.assertEqual(ai.call_args.args[0], ["c.png", "b.png", "a.png"])
        return result["common"]

    def test_same_image(self):
        self.assertEqual(self.compare(3), ["a.png"])

    def test_same_index_different_image(self):
        self.assertEqual(self.compare(1), [])

    def test_conflict(self):
        self.assertEqual(self.compare(3, visible_number="211"), [])
        self.assertEqual(self.compare(3, listing_use="non_office"), [])

    def test_guard(self):
        for row, code in [(dict(self.row, conclusion="通过"), 409),
                          (dict(self.row, address="changed"), 409), (self.row, 422)]:
            with patch.object(review.store, "get_record", return_value=row), \
                    patch.object(review, "_compare") as compare, self.assertRaises(HTTPException) as ctx:
                review.review(1, self.row)
            self.assertEqual(ctx.exception.status_code, code)
            compare.assert_not_called()

    def test_blind_prompt_still_checks_plate(self):
        ai = review.deepseek_client
        with patch.object(ai.config, "DEEPSEEK_API_KEY", "test-only"), \
                patch.object(ai, "_comparison_photo", return_value="data:image/png;base64,AA=="), \
                patch.object(ai, "_chat_content", return_value='{"visible_number":"211"}') as chat:
            result = ai.compare_images(["a"], ["b"], address=self.row["address"], blind=True)
        self.assertNotIn(self.row["address"], str(chat.call_args))
        self.assertIn("211", result["reason"])
