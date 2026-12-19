"""公开名片、宣传册和同批搜索复用的离线验收。"""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import tests
from server import config, email_enrich as mail, store
from server.steps import contact_brochure as pdf, serper_enrich as search
from tests.test_serper_live_regressions import JOHN, EMAIL, PHONE
from tests.test_email_enrich import CARD


WHO = dict(JOHN["who"], phone="2135550123")
URL = "https://www.kidder.com/flyer.pdf"
TEXT = f"John Anthony\nLos Angeles, CA\nDirect: {PHONE}\n{EMAIL}"


def brochure():
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject

    writer = PdfWriter()
    page = writer.add_blank_page(612, 792)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"):
        DictionaryObject({NameObject("/F1"): font})})
    stream = DecodedStreamObject()
    instructions = "BT /F1 12 Tf 50 730 Td 18 TL " + " T* ".join(
        f"({line}) Tj" for line in TEXT.splitlines()) + " ET"
    stream.set_data(instructions.encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class ContactSupplementTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=root, DB_PATH=root / "private.db",
                                        SERPER_API_KEY="mock-serper", EMAIL_ENRICH_ENABLED=True,
                                        EMAIL_ENRICH_MIN_CONF=50))
        self.enterContext(patch.object(search, "_COOLDOWN", {}))
        self.post = self.enterContext(patch.object(search, "_post_search", return_value=({"organic": []}, 200)))
        self.read = self.enterContext(patch.object(search, "_read_public_profile", return_value=""))
        self.enterContext(patch.object(mail, "association_contact", return_value={"status": "miss"}))
        self.enterContext(patch.object(mail.directory, "lookup_broker", return_value={}))
        store.init_db()

    def test_same_batch_refresh_only_pays_once_per_query(self):
        with mail.contact_batch():
            for idx in range(2):
                row = dict(CARD, address=f"10{idx} Main St, Irvine, CA 92614",
                           listing_url=CARD["listing_url"] + str(idx))
                result = mail.enrich_record(store.get_record(store.insert_record(row)), refresh_miss=True)
                self.assertEqual(result["status"], "miss")
            self.assertTrue(any(s["cached"] for s in result["email_trace"]["steps"]))
            self.assertEqual(self.post.call_count, 2)
        with mail.contact_batch():
            mail.resolve(CARD, refresh_miss=True)
            self.assertEqual(self.post.call_count, 4)

    def test_revalidate_shared_search_for_other_number(self):
        self.post.return_value = ({"organic": [dict(title="John Anthony | Kidder Mathews",
            link=URL, snippet=f"Los Angeles, CA. Direct: {PHONE}. {EMAIL}")]}, 200)
        cache = mail.directory.BrokerCache()
        first = search._run_queries(WHO, lambda: False, cache=cache)
        second = search._run_queries(dict(WHO, phone="2135550199"), lambda: False, cache=cache)
        self.assertEqual(first["email"], EMAIL)
        self.assertEqual(second["status"], "conflict")
        self.post.assert_called_once()

    def test_duplicate_error_does_not_retry_paid_search(self):
        self.post.return_value = (None, 503)
        with mail.contact_batch():
            for _ in range(2):
                self.assertEqual(mail.resolve(CARD, refresh_miss=True)["status"], "api_error")
        self.post.assert_called_once()

    def test_company_and_phone_second_query(self):
        search._run_queries(WHO, lambda: False)
        self.assertEqual(self.post.call_count, 2)
        for expected in ("John Anthony", "Kidder Mathews", PHONE):
            self.assertIn(expected, self.post.call_args.args[0])

    def test_only_approved_official_match_reused(self):
        proof = dict(kind="Google定位公司官网", source="Serper", url="https://www.cbre.com/people/jane-doe", score=95)
        row = dict(CARD, id=200, phone="9495550123")
        peer = dict(row, id=201, email="jane.doe@cbre.com", quality={"contacts":{"email":proof}})
        with patch.object(store, "recent_broker_contacts", return_value=[peer]), \
                patch.object(store, "shared_broker_phone", return_value=False) as shared:
            self.assertEqual(mail.resolve(row, allow_paid=False)["email"], peer["email"])
            self.assertEqual(mail.resolve(row, allow_paid=False, min_conf=97)["status"], "low_score")
            shared.return_value = True
            self.assertNotIn("email", mail.resolve(row, allow_paid=False))
            shared.return_value = False
            proof["url"] = "https://cbre.com.other.invalid/team"
            self.assertNotIn("email", mail.resolve(row, allow_paid=False))
        self.post.assert_not_called()

    def test_team_directory_requires_visible_person_and_region(self):
        self.read.return_value = f"<h2>John Anthony</h2><p>Los Angeles, CA</p><p>Direct: {PHONE}</p><p>{EMAIL}</p>"
        items = [dict(title="Our people", snippet="John Anthony", link="https://www.kidder.com/team/")]
        result = search._fetch_team_page(items, WHO, lambda: False)
        self.assertEqual(result["email"], EMAIL)
        self.read.return_value = self.read.return_value.replace("John Anthony", "Jane Smith")
        self.assertNotIn("email", search._fetch_team_page(items, WHO, lambda: False))

    def test_real_pdf_roundtrip_and_revalidation(self):
        data = brochure()
        self.read.return_value = (data, [URL])
        items = [dict(title="For Lease", snippet="John Anthony", link=URL)]
        result = search._fetch_team_page(items, WHO, lambda: False)
        self.assertEqual(result["email"], EMAIL)
        self.assertEqual(result["kind"], "经纪公司官网宣传 PDF")
        self.assertEqual(search._revalidate_cached(result, WHO)["email"], EMAIL)
        self.assertNotIn("email", search._revalidate_cached(result, dict(WHO, phone="2135550111")))

    def test_bad_pdf_and_untrusted_source(self):
        for text in [TEXT.replace("Direct", "Office"), TEXT + "\nJane Doe\njdoe@kidder.com",
                     TEXT.replace("CA", "NV"), TEXT.replace("John Anthony", "Jane Smith"),
                     TEXT.replace(PHONE, "213-555-0177")]:
            self.assertNotIn("email", search._parse_brochure([text], URL, WHO))
        self.assertNotIn("email", search._parse_brochure([TEXT], "https://files.kidder.com/flyer.pdf", WHO))
        self.assertEqual(pdf.extract_pages(b"not-pdf"), [])
        self.assertEqual(pdf.extract_pages(b"%PDF-" + bytes(pdf.MAX_BYTES)), [])
