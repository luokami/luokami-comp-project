import base64
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

import tests
from server import deepseek_client as ai, excel_export as excel
from server.steps import streetview


def reply(content, finish="stop"):
    return {"choices": [{"finish_reason": finish, "message": {"content": content}}]}


class VisionRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.multiple(ai.config, DEEPSEEK_API_KEY="offline",
                                         DEEPSEEK_VISION_MODEL="deepseek-v4.1-flash"))
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / "r8_maps_review_35_-122_12_abc_1.png"
        Image.new("RGB", (400, 300)).save(self.path)

    def test_only_street_copy_resized(self):
        Image.effect_noise((1440, 900), 60).convert("RGB").save(self.path)
        original = self.path.read_bytes()
        encoded = ai._data_url(str(self.path))
        self.assertTrue(encoded.startswith("data:image/jpeg;base64,"))
        data = base64.b64decode(encoded.split(",")[1])
        self.assertLess(len(data), len(original))
        with Image.open(io.BytesIO(data)) as im:
            self.assertEqual(im.size, (960, 600))
        self.assertEqual(original, self.path.read_bytes())
        source = self.folder / "r8_photo0.png"
        source.write_bytes(original)
        self.assertTrue(ai._data_url(str(source)).startswith("data:image/png;"))

    def pick(self):
        return ai.pick_best_streetviews([str(self.path)], address="1900 Example Street")

    def test_flash_pick_uses_compact_answer_and_respects_number(self):
        with patch.object(ai, "_post_chat") as call:
            call.return_value = reply('{"best":[1],"visible_number":"1900"}')
            self.assertEqual(self.pick(), [1])
            call.assert_called_once()
            self.assertEqual(call.call_args.args[0]["thinking"], {"type": "disabled"})
            call.return_value = reply('{"best":[1],"visible_number":1800}')
            self.assertEqual(self.pick(), [])
            with patch.object(streetview, "read_with_recovery", return_value=[str(self.path)]):
                result = streetview.check_street_view("1900 Example Street", tag="r8")
            self.assertEqual(result["status"], "suspect")
            self.assertIn("门牌 1800，目标门牌 1900", result["message"])
            self.assertEqual(result["screenshot"], str(self.path))
            call.return_value = reply('{"best":[]}')
            self.assertEqual(self.pick(), [])
            with patch.object(ai.config, "DEEPSEEK_VISION_MODEL", "other-model"):
                self.pick()
                self.assertNotIn("thinking", call.call_args.args[0])

    def test_invalid_or_truncated_answer_is_technical_not_empty_selection(self):
        for data in (reply("", "length"), reply('{"best":[1]}', "length"),
                     reply('{"best":[1]}', "content_filter"), reply('{"best":[1]}', "error"),
                     reply(""), reply("sample-secret"), reply('{"best":[9]}'), reply("{}"), {}):
            with self.subTest(data=data), patch.object(ai, "_post_chat", return_value=data) as call:
                with self.assertRaises(ai.VisionError) as error:
                    self.pick()
                self.assertNotIn("sample-secret", str(error.exception))
                call.assert_called_once()

    def test_transfer_failure_never_replayed_or_leaked(self):
        for error in (httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.WriteError):
            with patch.object(ai, "_post_chat", side_effect=error("sample-secret")) as call:
                with self.assertRaisesRegex(ai.VisionError, error.__name__) as caught:
                    self.pick()
                self.assertNotIn("sample-secret", str(caught.exception))
                call.assert_called_once()

    def test_one_off_handshake_failures_share_three_attempt_budget(self):
        with patch.object(ai.provider_http, "connection") as client, patch.object(ai.time, "sleep"), \
                patch.object(ai.proxy_runtime, "wait_ready", return_value=True), \
                patch.object(ai.proxy_runtime, "url", return_value=""), \
                patch.object(ai.proxy_runtime, "recover", return_value=False):
            post = client.return_value.__enter__.return_value.post
            post.side_effect = httpx.ConnectError("tls")
            with self.assertRaisesRegex(ai.VisionError, "握手"):
                self.pick()
            self.assertEqual(post.call_count, 3)

    def test_backfill_keeps_review_after_timeout_without_billing_on_next_export(self):
        row = dict(id=8, address="1900 Example Street", screenshots=[])
        with patch.object(streetview, "read_with_recovery", return_value=[str(self.path)]), \
                patch.object(ai, "_post_chat", side_effect=httpx.ReadTimeout("sample-secret")) as call, \
                patch.object(excel.store, "get_record", return_value=row), \
                patch.object(excel.store, "save_photo_backfill",
                             side_effect=lambda original, paths: row.update(screenshots=paths) or True), \
                patch.object(excel.browser, "close_current"), patch.object(excel, "_bprint") as log, \
                patch.dict(excel._BACKFILL_STATE, stop=False, ok=0, done=0):
            excel._backfill_parallel([row], allow_streetview=True)
            self.assertEqual(excel._BACKFILL_STATE["ok"], 0)
            self.assertEqual(row["screenshots"], [str(self.path)])
            self.assertFalse(excel._needs_photo(row))
            self.assertEqual(excel._image_layout([row])[0][0][1], [])
            excel._backfill_parallel([row], allow_streetview=True)
            self.assertIn("ReadTimeout", str(log.call_args_list))
            self.assertNotIn("sample-secret", str(log.call_args_list))
            call.assert_called_once()
