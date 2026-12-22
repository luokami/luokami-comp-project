import unittest
import tests
from tests import test_listing_pipeline as fixture
from server import pipeline


class AmbiguousUseFlowTests(unittest.TestCase):
    setUp = fixture.ListingPipelineTests.setUp
    run_listing = fixture.ListingPipelineTests.run_listing

    def listing(self, label="Commercial"):
        pipeline.streetview.download_photo_urls.return_value = ["photo.jpg"]
        return self.run_listing("crexi", {
            "spaces": [fixture.suite(101, 800, 1250, use_type=label)],
            "photo_urls": ["https://example.org/photo.jpg"],
        })

    def test_unclear_label_continues_and_photos_can_confirm_office(self):
        pipeline.deepseek_client.check_office_photos.return_value = {"conclusion":"office"}
        row = self.listing("Office / Retail")
        self.assertEqual(row["conclusion"], "通过")
        pipeline.smarty.verify_address.assert_called()
        pipeline.streetview.check_street_view.assert_called()
        self.assertIs(pipeline.streetview.check_street_view.call_args.kwargs["office_verified"], True)

    def test_streetview_can_confirm_use_after_uncertain_photos(self):
        pipeline.deepseek_client.check_office_photos.return_value = {"conclusion":"uncertain"}
        pipeline.streetview.check_street_view.return_value = {
            "status":"pass", "message":"基本对应", "detail":{"listing_use":"office"}}
        self.assertEqual(self.listing("Flex")["conclusion"], "通过")
        self.assertIs(pipeline.streetview.check_street_view.call_args.kwargs["office_verified"], False)

    def test_insufficient_evidence_is_reviewed_after_streetview(self):
        pipeline.deepseek_client.check_office_photos.return_value = {"conclusion":"uncertain"}
        pipeline.streetview.check_street_view.return_value = {
            "status":"pass", "message":"基本对应", "detail":{"listing_use":"unknown"}}
        row = self.listing()
        self.assertEqual(row["conclusion"], "不通过")
        self.assertIn("已完成照片和街景", row["notes"])
        pipeline.streetview.check_street_view.assert_called()

    def test_explicit_retail_still_excluded_before_network_verification(self):
        self.assertEqual(self.listing("Retail")["conclusion"], "不通过")
        pipeline.smarty.verify_address.assert_not_called()

    def test_clear_office_preferred_over_larger_ambiguous_suite(self):
        row = self.run_listing("crexi", {"spaces":[
            fixture.suite(101, 1200, 1500, use_type="Office/Retail"),
            fixture.suite(102, 800, 1250, use_type="Office")]})
        self.assertEqual(row["conclusion"], "通过")
        self.assertIn("102", row["price"])

    def test_streetview_use_conflict_cannot_be_overridden_by_photo(self):
        pipeline.deepseek_client.check_office_photos.return_value = {"conclusion":"office"}
        pipeline.streetview.check_street_view.return_value = {
            "status":"pass", "message":"基本对应", "detail":{"listing_use":"non_office"}}
        self.assertEqual(self.listing()["conclusion"], "不通过")

    def test_shared_gallery_does_not_confirm_ambiguous_suite_alone(self):
        pipeline.deepseek_client.check_office_photos.return_value = {"conclusion":"office"}
        pipeline.streetview.download_photo_urls.return_value = ["photo.jpg"]
        pipeline.streetview.check_street_view.return_value = {
            "status":"pass", "message":"基本对应", "detail":{"listing_use":"unknown"}}
        row = self.run_listing("crexi", {
            "shared_gallery":True,
            "spaces":[fixture.suite(101,800,1250,use_type="Commercial")],
            "photo_urls":["https://example.org/photo.jpg"]})
        self.assertEqual(row["conclusion"], "不通过")
