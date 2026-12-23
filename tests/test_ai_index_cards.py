import unittest
from unittest.mock import patch

from server import card_rescue
from server.steps import cimls, nai
from tests.test_cimls_source import sample
from tests.test_nai_source import DETAIL, URL


class IndexCardRecovery(unittest.TestCase):
    def test_cimls_uses_only_one_loaded_card_and_keeps_skipped_id(self):
        html = sample("Los+Angeles").replace("Office - 18645 Sherman Way", "Office – 18645 Sherman Way")
        with patch.object(cimls, "_public_get", return_value=(html, None)) as read, \
                card_rescue.collecting() as evidence:
            result = cimls.search_candidates("Los Angeles", "CA", 0, 5000)
        read.assert_called_once()
        (url, (text, _)), = evidence.items()
        self.assertTrue(url.startswith("https://www.cimls.com/lease-listing/395270/"))
        self.assertEqual(card_rescue.identity("cimls", url), "395270")
        self.assertIn("18645 Sherman Way, Los Angeles, CA", text)
        self.assertNotIn("Santa Monica Blvd", text)
        self.assertEqual(result["skipped_listing_ids"], ["395270"])
        self.assertTrue(result["candidates"])

    def test_cimls_rejects_contradictions_and_hidden_fields(self):
        for value in ("Retail - 18645 Sherman Way", "Office – <script>18645 Sherman Way</script>",
                      "Office – 18645 Sherman Way, Expired", "Office – Dental Office",
                      "Office – 18645 Sherman Way, San Diego, CA"):
            old = "Office - 18645 Sherman Way" + (", Los Angeles, CA" if "San Diego" in value else "")
            html = sample("Los+Angeles").replace(old, value)
            with self.subTest(value=value), patch.object(cimls, "_offer_visible") as offer:
                cimls._parse_list(html, "Los Angeles", "CA", 1, 40)
                offer.assert_not_called()

    def test_nai_verified_inline_address_needs_no_ai(self):
        html = DETAIL.replace('class="nai-lp-addr">851 Irwin St, ',
                              'class="nai-lp-addr"><span>851 Irwin St</span>,<br/>')
        with patch.object(nai, "_locations", return_value=([URL], None)), \
                patch.object(nai, "_read", return_value=(html, None)) as read, \
                patch.object(nai, "_offer_visible") as offer:
            result = nai.search_candidates("San Rafael", "CA", 0, 5000)
        offer.assert_not_called()
        read.assert_called_once_with(URL)
        self.assertEqual(result["candidates"][0]["address"], "851 Irwin St, San Rafael, CA 94901")

    def test_nai_split_fields_need_same_identity_and_locality(self):
        html = DETAIL.replace('class="nai-lp-addr">851 Irwin St, ', 'class="nai-lp-addr">')
        for change, replacement in (("", ""), ('"type":"lease"', '"type":"sale"'),
                                    ('"id":"851', '"id":"852'), ("San Rafael", "Novato"),
                                    ("Office (Office Building)", "Retail"),
                                    ("For lease", "Sold"), ("<h1>851", "<h1>852")):
            with self.subTest(change=change), patch.object(nai, "_locations", return_value=([URL], None)), \
                    patch.object(nai, "_read", return_value=(html.replace(change, replacement), None)) as read, \
                    card_rescue.collecting() as evidence:
                result = nai.search_candidates("San Rafael", "CA", 0, 5000)
                read.assert_called_once_with(URL)
                self.assertFalse(result["candidates"])
                if change:
                    self.assertFalse(evidence)
                else:
                    self.assertEqual(list(evidence), [URL])
                    self.assertEqual(card_rescue.identity("nai", URL), URL)
                    self.assertEqual(evidence[URL][0], "851 Irwin St\nSan Rafael, CA 94901\nFor lease\nOffice (Office Building)")
                    self.assertEqual(result["skipped_listing_ids"], [URL])
