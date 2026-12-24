from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import tests
from server import config
from server.steps import officespace as office, streetview as sv, cbre
from server.terms_quality import assess_terms


class SixReviewTests(unittest.TestCase):
    def test_missing_original_is_never_same_building_pass(self):
        with patch.object(sv, "_maps_cancelled", return_value=False), \
                patch.object(sv, "dedupe_photos", side_effect=lambda p, **kw:p), \
                patch.object(sv.deepseek_client, "pick_best_streetviews", return_value=[1]), \
                patch.object(sv, "_select_views", return_value=([], ["street.png"])):
            result = sv._assess_views("123 Main St", ["street.png"], [],
                        require_original=False, shared_gallery=False, check_business=True,
                        business_search=False, office_verified=True, progress=None)
        self.assertEqual(result["status"], "suspect")
        self.assertEqual(result["detail"]["matched_views"], [])

    def test_missing_url_expiry_is_not_refreshed_by_reads(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(config, "DATA_DIR", Path(folder)):
            with patch.object(office.time, "time", return_value=100):
                office._missing_list("https://www.officespace.com/ca/test?page=2", 2, 404)
            with patch.object(office.time, "time", return_value=200):
                self.assertEqual(office._missing_cache("https://www.officespace.com/ca/test?page=2"), 404)
                self.assertIsNone(office._missing_cache("https://www.officespace.com/ca/test"))
                with patch.object(office.browser, "new_page_in") as opened:
                    result = office.search_candidates("test", "ca", 0, 5000, page=2, _session={})
                    self.assertEqual(result["http_status"], 404)
                    self.assertFalse(result.get("not_found") or result.get("last_page"))
                    opened.assert_not_called()
            with patch.object(office.time, "time", return_value=21701):
                self.assertIsNone(office._missing_cache("https://www.officespace.com/ca/test?page=2"))

    def test_explicit_unit_only(self):
        for header in ("USD/SF/Month", "$/SF/MO"):
            lines = cbre._detail_lines("Lease Rate ("+header+")\n2.70\nAvailable Area\n5,506 SF")
            rate = cbre._detail_rate(lines)
            self.assertAlmostEqual(assess_terms(dict(source="cbre",price=rate,area="5506"))["base_monthly"], 14866.2)
        self.assertIsNone(assess_terms(dict(source="cbre",price="$2.70/MO",area="5506"))["base_monthly"])
