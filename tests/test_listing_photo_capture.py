"""No browser/network: only trusted loaded IMG nodes may become source captures."""
from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import tests
from server.steps import listing_photo_capture as capture, streetview


URL = "https://www.cbre.com/properties/details/US-SMPL-80951/river-park"
ASSETS = [f"https://www.cbre.com/resources/fileassets/US-SMPL-80951/a/Photo_{i}.jpg" for i in range(4)]


class ListingPhotoCaptureTests(unittest.TestCase):
    def setUp(self):
        self.page = Mock(url=URL)
        self.body, self.images = Mock(), Mock()
        self.body.inner_text.return_value = "1451 River Park Drive Office For Lease"
        self.page.locator.side_effect = lambda name: self.body if name == "body" else self.images
        self.images.all.return_value = []
        self.response = SimpleNamespace(status=200, url=URL, headers={})
        self.slot = SimpleNamespace(acquired=True, cooling=True, cooldown=Mock())
        pacing = Mock()
        pacing.try_acquire.side_effect = lambda *a, **kw: nullcontext(self.slot)
        self.enterContext(patch.object(capture, "SharedPacing", return_value=pacing))
        self.open = self.enterContext(patch.object(capture.listing_access, "open_page", return_value=self.response))
        self.new = self.enterContext(patch.object(capture.browser, "new_page_in", return_value=self.page))
        self.close = self.enterContext(patch.object(capture.browser, "safe_close"))
        self.stop = self.enterContext(patch.object(capture.browser, "stop_requested", return_value=False))
        self.enterContext(patch.object(capture.browser, "read_scope", side_effect=lambda *a, **kw: nullcontext()))
        self.enterContext(patch.object(capture.browser, "interruptible_sleep"))
        self.save = self.enterContext(patch.object(streetview, "_save_photo", side_effect=lambda b, tag, n, **kw: f"capture{n}.png"))
        self.log = self.enterContext(patch.object(capture.request_log, "record_event"))

    def image(self, url, **fields):
        element = Mock()
        element.evaluate.return_value = dict(src=url, complete=True, visible=True, width=1600, height=1000, uncovered=True)
        element.evaluate.return_value.update(fields)
        element.screenshot.return_value = b"validated later"
        return element

    def test_only_loaded_matching_images_capture_and_close_own_page(self):
        self.images.all.return_value = [self.image("https://www.cbre.com/other.jpg"), self.image(ASSETS[0]),
                                       self.image(ASSETS[0]), self.image(ASSETS[1]), self.image(ASSETS[2])]
        result = capture.capture_listing_photos(URL, ASSETS, "r7")
        self.assertEqual(result, ["capture0.png", "capture1.png", "capture2.png"])
        self.assertEqual(self.save.call_count, 3)
        self.assertTrue(all(c.kwargs.get("rendered") for c in self.save.call_args_list))
        self.close.assert_called_once_with(self.page)

    def test_http_denial_and_visible_challenge_never_capture(self):
        self.response.status = 403
        self.assertEqual(capture.capture_listing_photos(URL, ASSETS, "r7", paced=True), [])
        self.slot.cooldown.assert_called_once_with(180)
        self.response.status = 200
        self.body.inner_text.return_value = "Verify you are human"
        self.assertEqual(capture.capture_listing_photos(URL, ASSETS, "r7"), [])
        self.save.assert_not_called()

    def test_redirect_or_different_asset_identity_is_not_accepted(self):
        self.page.url = URL.replace("80951", "99999")
        self.assertEqual(capture.capture_listing_photos(URL, ASSETS, "r7"), [])
        self.page.url = URL
        self.images.all.return_value = [self.image(ASSETS[0] + "?id=wrong")]
        self.assertEqual(capture.capture_listing_photos(URL, [ASSETS[0] + "?id=right"], "r7"), [])
        self.save.assert_not_called()

    def test_resize_variants_match_but_broken_hidden_and_small_images_do_not(self):
        def state_image(**fields):
            element = self.image(ASSETS[0])
            element.evaluate.return_value.update(fields)
            return element
        self.images.all.return_value = [state_image(complete=False), state_image(visible=False),
                                       state_image(width=40, height=40), self.image(ASSETS[0] + "?width=800&id=7")]
        self.assertEqual(capture.capture_listing_photos(URL, [ASSETS[0] + "?width=1600&id=7"], "r7"), ["capture0.png"])

    def test_cooldown_or_cancellation_does_not_open_a_page(self):
        self.slot.acquired = False
        self.assertEqual(capture.capture_listing_photos(URL, ASSETS, "r7"), [])
        self.new.assert_not_called()
        self.slot.acquired = True
        self.stop.return_value = True
        self.assertEqual(capture.capture_listing_photos(URL, ASSETS, "r7"), [])
        self.new.assert_not_called()

    def test_occlusion_or_image_change_during_capture_drops_result(self):
        covered = self.image(ASSETS[0], uncovered=False)
        self.images.all.return_value = [covered]
        self.assertEqual(capture.capture_listing_photos(URL, ASSETS, "r7"), [])
        covered.screenshot.assert_not_called()
        for changed in (dict(src=ASSETS[1]), dict(uncovered=False), dict(complete=False),
                        dict(visible=False), dict(width=40)):
            element = self.image(ASSETS[0])
            state = element.evaluate.return_value
            element.evaluate.side_effect = [state, state, dict(state, **changed)]
            self.images.all.return_value = [element]
            self.assertEqual(capture.capture_listing_photos(URL, ASSETS, "r7"), [])
            element.screenshot.assert_called_once()
        self.save.assert_not_called()

    def test_save_failures_do_not_repeat_screenshots_indefinitely(self):
        self.images.all.return_value = [self.image(u) for u in ASSETS]
        self.save.side_effect = OSError("full")
        self.assertEqual(capture.capture_listing_photos(URL, ASSETS, "r7"), [])
        self.assertEqual(self.save.call_count, 3)

    def test_later_verification_discards_partial_captures_and_reports_zero(self):
        self.images.all.return_value = [self.image(ASSETS[0])]
        self.body.inner_text.side_effect = ["Office For Lease", "Verify you are human"]
        self.assertEqual(capture.capture_listing_photos(URL, ASSETS, "r7"), [])
        self.save.assert_called_once()
        event = self.log.call_args.kwargs
        self.assertEqual(event["valid_count"], 0)
        self.assertEqual(event["outcome"], "failure")


if __name__ == "__main__":
    unittest.main()
