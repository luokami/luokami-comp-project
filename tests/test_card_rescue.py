import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import card_rescue as cr, pipeline
from server.steps import nai
from tests.test_nai_source import URL, DETAIL


class RescueTests(unittest.TestCase):
    text = "Office for lease\n123 Main St\nLos Angeles, CA 90012"
    url = "https://www.loopnet.com/Listing/main/1234/"
    address = "123 Main St, Los Angeles, CA 90012"

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(cr.config, DATA_DIR=root, DEEPSEEK_API_KEY="offline",
                                         DEEPSEEK_BASE_URL="offline"))
        self.row = dict(address=self.address, confidence=.99, id=1)
        self.ai = self.enterContext(patch.object(cr, "_recognize_urls", return_value=[self.row]))
        self.logs = []

    def run_page(self, source="loopnet", url=None, key="1234", text=None, **kw):
        with cr.collecting() as evidence:
            cr.offer_text(url or self.url, text or self.text)
        result = dict(status="pass", skipped_listing_ids=[key], skipped_count=1,
                      candidates=[], _rescue_cards=evidence)
        result.update(kw)
        cr.supplement(result, source, "Los Angeles", "CA", lambda: False,
                      lambda msg,*args:self.logs.append(msg))
        return result

    def test_all_sources_and_price_is_never_generated(self):
        paths = {
            "loopnet": "/Listing/main/1234/", "cityfeet": "/cont/listing/main/1234",
            "crexi": "/lease/properties/1234/example", "commercialcafe": "/commercial-property/us/ca/main/",
            "commercialsearch": "/commercial-property/us/ca/main/",
            "cbre": "/properties/properties-for-lease/commercial-space/details/US-SMPL-1234/example",
            "officespace": "/ca/los-angeles/1234-main", "cimls": "/lease-listing/1234/office-main"}
        self.assertEqual(set(paths) | {"nai"}, set(pipeline.FEEDS))
        for source, path in paths.items():
            url = "https://www." + pipeline.FEEDS[source][2] + path
            key = cr.identity(source, url)
            self.assertTrue(key, source)
            page = self.run_page(source, url, key)
            self.assertEqual(len(page["candidates"]), 1, (source,self.logs))
            candidate = page["candidates"][0]
            self.assertEqual(candidate["listing_url"], url)
            self.assertTrue(pipeline._detail_needed(candidate, source, pipeline.FEEDS[source][0], "unknown"))
            self.assertFalse(candidate["price"])
            self.assertEqual(page["skipped_count"], 1)

    def test_nai_reuses_validated_detail(self):
        html = DETAIL.replace('class="nai-lp-addr">851 Irwin St, ', 'class="nai-lp-addr">')
        self.row["address"] = "851 Irwin St, San Rafael, CA 94901"
        with patch.object(nai, "_locations", return_value=([URL], None)), \
                patch.object(nai, "_read", return_value=(html, None)) as read, cr.collecting() as ev:
            result = nai.search_candidates("San Rafael", "CA", 0, 5000)
            result["_rescue_cards"] = ev
            cr.supplement(result, "nai", "San Rafael", "CA", lambda:False, lambda *a:None)
        self.assertEqual(read.call_count,1)
        self.assertEqual(result["candidates"][0]["_preloaded_detail"]["area"], "1,775 SF")

    def test_same_link_and_content_only(self):
        self.run_page()
        self.assertTrue(self.run_page()["candidates"])
        self.assertEqual(self.ai.call_count,1)
        self.assertFalse(self.run_page(text=self.text.replace("123", "122"))["candidates"])
        self.assertEqual(self.ai.call_count,2)

    def test_reject_untrusted_sources_and_status(self):
        for changes in (dict(key="1235"), dict(blocked=True), dict(http_status=403), dict(status="fail"),
                        dict(page_ok=False), dict(empty=True), dict(not_found=True),
                        dict(requires_verification=True), dict(identity_conflict=True),
                        dict(auth_required=True), dict(bad_city=True),
                        dict(url=self.url.replace(".com", ".com.example")),
                        dict(url=self.url+"?x=1")):
            self.assertFalse(self.run_page(**changes)["candidates"])
        self.ai.assert_not_called()

    def test_unverified_address(self):
        for field,value in (("confidence",.94),("address","123 Main St, Venice, CA 90291"),
                            ("address","123 Main St, Los Angeles, CA 99999"),
                            ("address","123 Main St Suite 1, Los Angeles, CA 90012")):
            self.assertFalse(cr._address({**self.row,field:value}, self.text, "Los Angeles","CA"))

    def test_partial_and_failure(self):
        self.assertEqual(self.run_page(status="fail", rescue_address_only=True)["status"], "pass")
        self.ai.side_effect = TimeoutError()
        ok = dict(listing_url="https://www.loopnet.com/Listing/other/4567/")
        self.assertEqual(self.run_page(candidates=[ok],text=self.text+" offered")["candidates"], [ok])

    def test_ambiguous_or_ineligible(self):
        self.assertFalse(cr._address(self.row, self.text + "\nSte 271", "Los Angeles", "CA"))
        for prefix in ("Retail Only\n", "222 Oak St\nLos Angeles, CA 90012\n",
                       "123 Main St Ste 201, Los Angeles, CA 90012\n"):
            self.assertFalse(cr._address(self.row, prefix + self.text, "Los Angeles", "CA"))
        suite = "123 Main St Ste 201, Los Angeles, CA 90012"
        for label in ("Suite A", "Suite #B102", "Ste 271", "Ste271", "#B"):
            self.assertFalse(cr._address(dict(self.row, address=suite),
                                         suite + "\n" + label, "Los Angeles", "CA"))
        self.assertFalse(cr._address(dict(self.row, address=suite),
                                     suite + "\n" + suite.replace("201", "202"), "Los Angeles", "CA"))

    def test_cancel_no_work(self):
        with cr.collecting() as ev:
            cr.offer_text(self.url,self.text)
            page = dict(_rescue_cards=ev,status="pass",skipped_listing_ids=["1234"])
            cr.supplement(page, "loopnet","Los Angeles","CA",lambda:True,print)
            self.ai.assert_not_called()

    def test_no_duplicate_image_encoding_or_address_checks(self):
        with patch.object(cr.card_screen, "_image_url", wraps=cr.card_screen._image_url) as encode, \
                patch.object(cr, "_address", wraps=cr._address) as validate:
            self.assertTrue(self.run_page()["candidates"])
            self.assertEqual((encode.call_count, validate.call_count), (1, 1))
            self.assertTrue(self.run_page()["candidates"])
            self.assertEqual((encode.call_count, validate.call_count), (1, 2))
            self.ai.assert_called_once()


class RecognitionTests(unittest.TestCase):
    def test_duplicate_model_ids(self):
        with patch.object(cr.deepseek_client,"_chat_content",
                          return_value='{"cards":[{"id":1},{"id":1}]}'):
            with self.assertRaises(ValueError):
                cr._recognize_urls(["data:image/jpeg;base64,AA=="] * 2)


class PipelineRescue(unittest.TestCase):
    def test_rescues_before_retry_without_completing_partial_page(self):
        from tests.test_listing_pipeline import ListingPipelineTests
        from server import store, card_capture
        from server.steps import crexi
        ListingPipelineTests.setUp(self)
        url = "https://www.crexi.com/lease/properties/12345/main"
        addr = "123 Example St, Birmingham, AL 35203"

        def listing(*args, **kwargs):
            card_capture.missing(url, dict(url=url, text="Office\n" + addr))
            return dict(status="fail", retryable=True, candidates=[], message="missing",
                        rescue_address_only=True, total_pages=1, page_ok=True,
                        skipped_count=1, skipped_listing_ids=[url])

        with patch.multiple(cr.config, DEEPSEEK_API_KEY="offline", DEEPSEEK_BASE_URL="offline"), \
                patch.object(cr, "_recognize_urls", return_value=[dict(id=1,address=addr,confidence=.99)]) as ai, \
                patch.object(crexi,"search_candidates",side_effect=listing) as read, \
                patch.object(crexi,"fetch_broker_info",return_value={"gone":True}) as detail:
            runner = pipeline.TaskRunner("offline", dict(city="Birmingham",state="AL",
                                         source="crexi",workers=1,target=1,price_min=500,price_max=2000))
            runner.run()
        self.assertEqual(read.call_count, 1)
        self.assertEqual(ai.call_count, 1)
        self.assertEqual(detail.call_count, 1)
        self.assertEqual(runner.approved, 0)
        self.assertFalse(store.page_seen_set(store.page_key("Birmingham","AL",500,2000,source="crexi")))

