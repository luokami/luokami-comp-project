import unittest
from unittest.mock import Mock,patch
import tests
from server.steps import streetview
from server.steps import opencorporates


class AddressMainImageTests(unittest.TestCase):
    def setUp(self):
        from tests.maps_capture_fixture import inline_capture
        self.enterContext(patch.object(streetview, "_execute_maps_capture", side_effect=inline_capture))

    def test_company_query_keeps_street_names_and_removes_only_real_units(self):
        a=opencorporates._strip_unit("123 Stevens St Ste. 5, City, CA 90001-1234")
        b=opencorporates._strip_unit("123 Sterling St #5, City, CA 90001-5555")
        self.assertIn("Stevens",a)
        self.assertIn("Sterling",b)
        self.assertNotEqual(opencorporates._cache_key(a),opencorporates._cache_key(b))
        self.assertNotIn("Ste.",a)
        self.assertNotIn("#5",b)
        self.assertNotIn("1234",a)

    def test_company_success_never_reuses_previous_block_page_screenshot(self):
        oc=opencorporates
        with patch.object(oc,"_cache_get",return_value=None), \
                patch.object(oc,"_breaker_check",return_value=None), \
                patch.object(oc,"_throttle"), patch.object(oc.time,"sleep"), \
                patch.object(oc.browser,"read_with_recovery",
                             side_effect=[(None,"blocked.png","blocked"),(2,"","")]), \
                patch.object(oc,"_breaker_on_success"), patch.object(oc,"_cache_put") as save:
            result=oc.check_duplicates("123 Stevens St, City, CA 90001")
            self.assertEqual(result["status"],"pass")
            self.assertEqual(result["screenshot"],"")
            self.assertEqual(save.call_args.args[-1],"")

    def test_failed_front_view_does_not_substitute_a_side_view(self):
        page=Mock()
        page.wait_for_function.side_effect=streetview.PlaywrightTimeout("front not rendered")
        with patch.object(streetview,"_open_address_view",return_value=(35,-118,0,"front",(35.0002,-118))), \
                patch.object(streetview,"_google_throttle"), \
                patch.object(streetview,"_goto_retry"), \
                patch.object(streetview,"_google_blocked",return_value=False), \
                patch.object(streetview,"stop_requested",return_value=False), \
                patch.object(streetview,"_side_view") as side:
            with self.assertRaises(streetview.PlaywrightTimeout):
                streetview._capture_street_views(page,"123 Main St","test",max_views=1)
            side.assert_not_called()

    def test_single_view_without_ai(self):
        page=Mock()
        with patch.object(streetview,"new_maps_page",return_value=page), \
                patch.object(streetview,"_capture_street_views",return_value=["main.png"]) as capture, \
                patch.object(streetview,"close_maps_page") as close:
            result=streetview.capture_address_main("123 Main St Ste 5, City CA 90001","test")
            self.assertEqual(result["screenshot"],"main.png")
            self.assertEqual(capture.call_args.kwargs,{"max_views":1})
            self.assertNotIn("Ste",capture.call_args.args[1])
            close.assert_called_once_with(page)

    def test_missing_view_is_never_a_success(self):
        with patch.object(streetview,"new_maps_page"), \
                patch.object(streetview,"_capture_street_views",return_value=[]), \
                patch.object(streetview,"close_maps_page") as close:
            result=streetview.capture_address_main("123 Main St","test")
            self.assertEqual(result["status"],"suspect")
            self.assertFalse(result["screenshot"])
            close.assert_called_once()
