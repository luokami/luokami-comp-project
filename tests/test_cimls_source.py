import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import httpx

from server.steps import cimls
from server.terms_quality import assess_terms

FIXTURES = Path(__file__).parent / "fixtures" / "new_sources_cimls_nai"


def sample(name):
    return (FIXTURES / f"cimls-{name}.html").read_text(encoding="utf-8")


class CimlsSource(unittest.TestCase):
    def test_conflicting_heading_or_suite_and_medical_use_never_provide_a_quote(self):
        html = sample("395270")
        extra = "<h3>Office for Lease - $900 Month - 500 SqFt Available</h3>"
        self.assertTrue(cimls._parse_detail(html + extra, "395270")["unverified_address"])
        changed = html.replace("18645 Sherman Way", "18645 Sherman Way Suite 101", 1)
        self.assertTrue(cimls._parse_detail(changed, "395270")["unverified_address"])
        changed = html + "<h3>Property Description</h3><div>Dental office for lease</div>"
        self.assertTrue(cimls._parse_detail(changed, "395270")["excluded"])
        listing = sample("Los+Angeles")
        self.assertFalse(any("/493966/" in c["listing_url"] for c in
                             cimls._parse_list(listing, "Los Angeles", "CA", 1, 40)["candidates"]))
    def test_los_angeles_search_and_detail(self):
        with patch.object(cimls, "_public_get", side_effect=[
            (sample("Los+Angeles"), None), (sample("395270"), None)
        ]) as read:
            page = cimls.search_candidates("Los Angeles", "CA", 0, 5000)
            self.assertTrue(page["last_page"])
            self.assertIn("propertytype=3&type=lease", read.call_args.args[1])
            card = next(c for c in page["candidates"] if "/395270/" in c["listing_url"])
            self.assertEqual(card["price"], "")
            info = cimls.fetch_broker_info(card["listing_url"])
        self.assertEqual(info["address"], "18645 Sherman Way, Los Angeles, CA 91335")
        self.assertEqual(assess_terms(info)["base_monthly"], 1989.32)
        self.assertEqual(info["listing_updated"], "November 12th, 2026")
        self.assertEqual((info["agent"], info["phone"], info["email"]), ("Richard Paley", "", ""))
        self.assertTrue(info["contact_hidden"])
        self.assertEqual(len(info["photo_urls"]), 1)

    def test_single_monthly_and_exclude_mixed_use(self):
        page = cimls._parse_list(sample("Houston"), "Houston", "TX", 1, 40)
        self.assertFalse(any("/494037/" in c["listing_url"] for c in page["candidates"]))
        card = next(c for c in page["candidates"] if "/490746/" in c["listing_url"])
        self.assertEqual(card["photo_urls"], ["https://www.cimls.com/listing/images/cimls-lease-490746-thumb-1.jpg"])
        changed = sample("Houston").replace("490746-thumb-1.jpg", "999999-thumb-1.jpg")
        other = cimls._parse_list(changed, "Houston", "TX", 1, 40)
        self.assertFalse(next(c for c in other["candidates"] if "/490746/" in c["listing_url"])["photo_urls"])
        with patch.object(cimls, "_public_get", return_value=(sample("490746"), None)):
            row = cimls.candidates_from_urls([card["listing_url"]])["candidates"][0]
        self.assertIn("Suite B", row["address"])
        self.assertEqual(assess_terms(row)["base_monthly"], 4250)
        self.assertEqual(row["price"], "$4,250/MO")
        self.assertEqual(len(row["photo_urls"]), 3)

    def test_search_context_and_empty(self):
        html = sample("Sacramento")
        self.assertTrue(cimls._parse_list(html, "Sacramento", "CA", 1, 40)["empty"])
        for city, state, page in [("Fresno", "CA", 1), ("Sacramento", "TX", 1), ("Sacramento", "CA", 2)]:
            self.assertEqual(cimls._parse_list(html, city, state, page, 40)["status"], "fail")
        partial = sample("Los+Angeles").replace("Office - 18645 Sherman Way", "Office -")
        parsed = cimls._parse_list(partial, "Los Angeles", "CA", 1, 40)
        self.assertEqual(parsed["skipped_listing_ids"], ["395270"])
        self.assertTrue(parsed["candidates"])

    def test_heading_table_conflicts_and_foreign_gallery(self):
        html = sample("395270")
        for bad in (html.replace("$1.64", "$1.40-1.64"), html.replace("1,213", "1,500", 1),
                    html.replace("Available", "Building"), html.replace("$1.64", "$6,000")):
            self.assertIsNone(assess_terms(cimls._parse_detail(bad, "395270"))["base_monthly"])
        self.assertTrue(cimls._parse_detail(html, "490746")["unverified_address"])
        self.assertTrue(cimls._parse_detail("Property Listing No Longer Available for Lease" + html, "395270")["gone"])
        extra = '<img src="/listing/images/cimls-lease-490746-lrg-2.jpg">'
        self.assertEqual(len(cimls._parse_detail(html + extra, "395270")["photo_urls"]), 1)
        with patch.object(cimls, "_public_get") as read:
            for url in ("https://www.cimls.com/sale-listing/1/office-a", "https://www.cimls.com.evil/lease-listing/1/office-a"):
                self.assertTrue(cimls.fetch_broker_info(url)["unverified_address"])
            read.assert_not_called()

    def test_block_challenge_and_external_redirect(self):
        for response in (httpx.Response(403), httpx.Response(429), httpx.Response(200, text="Verify you are human"),
                         httpx.Response(302, headers={"Location": "https://other.example/"})):
            with patch.object(cimls.httpx, "stream", return_value=nullcontext(response)) as read:
                page = cimls.search_candidates("Houston", "TX", 0, 5000)
                self.assertEqual(page["status"], "fail")
                self.assertEqual(bool(page.get("blocked")), response.status_code != 302)
                self.assertEqual(read.call_count, 1)
