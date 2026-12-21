"""Smarty图片只改变布局，不改变地址、验证结果和警告。"""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile
from PIL import Image

import tests
from server.steps import smarty
from server import excel_export


class SmartyResultLayoutTests(unittest.TestCase):
    def test_export_embeds_the_compact_png_without_changing_its_pixels(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            picture = root / "r1_smarty_1.png"
            Image.new("RGB", (680, 189), "white").save(picture)
            row = dict(id=1, address="Hayden, ID", source="crexi", price="", area="", agent="",
                       phone="", email="", listing_url="", screenshots=[str(picture)])
            with patch.object(excel_export, "_needs_photo", return_value=False):
                output = excel_export.export_records([row], out_path=str(root / "result.xlsx"))
            with ZipFile(output) as book:
                media = [name for name in book.namelist() if name.startswith("xl/media/")]
                self.assertEqual(len(media), 1)
                self.assertEqual(book.read(media[0]), picture.read_bytes())

    def test_all_rows_and_escaped_values_remain_without_visible_header_or_footer(self):
        for ok in (True, False):
            rows = [("DPV 送验匹配", ok, "dpv_match = Y (footnotes: AABB)"),
                    ("ZIP / 城市-州", True, "Hayden, ID 83835-8670"),
                    ("USPS 标准化地址", True, "8475 N Government Way Ste 201, Hayden ID 83835-8670"),
                    ("投递提示", None, "NoStat <标记> & 空置")]
            page = smarty._result_card_html("8475 <Government> & Way", ok, rows)
            self.assertIn("8475 &lt;Government&gt; &amp; Way", page)
            self.assertIn("NoStat &lt;标记&gt; &amp; 空置", page)
            self.assertEqual(page.count("<tr>"), 4)
            self.assertIn("⚠️", page)
            self.assertIn("✅" if ok else "❌", page)
            self.assertNotIn("US Street Address API", page)
            self.assertNotIn("border-radius", page)

    def test_capture_uses_content_element_and_closes_page_on_failure(self):
        page = Mock()
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(smarty.config, "SHOTS_DIR", Path(directory)), \
                patch.object(smarty.browser, "new_page", return_value=page), \
                patch.object(smarty.browser, "safe_close") as close:
            result = smarty._result_card("r1072", "Hayden, ID", True, [("DPV", True, "Y")])
            self.assertRegex(Path(result).name, r"^r1072_smarty_\d+\.png$")
            page.locator.assert_called_once_with("#smarty-result")
            page.locator.return_value.screenshot.assert_called_once()
            self.assertNotIn("full_page", page.locator.return_value.screenshot.call_args.kwargs)
            close.assert_called_once_with(page)
            page.locator.return_value.screenshot.side_effect = TimeoutError("local fixture")
            self.assertEqual(smarty._result_card("r1072", "Hayden, ID", True, []), "")
            self.assertEqual(close.call_count, 2)
