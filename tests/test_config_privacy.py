"""Offline checks using synthetic configuration and HTTP failures only."""
import io
import json
import os
import runpy
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import httpx
import tests
from deploy_device3 import verify_external_apis as verify
from server import config, deepseek_client
from server.steps import smarty


class ConfigPrivacyTests(unittest.TestCase):
    def load_config(self, local, **env):
        with patch.dict(os.environ, env, clear=True), patch.object(Path, "mkdir"), \
                patch.object(Path, "exists", return_value=True), \
                patch.object(Path, "read_text", return_value=json.dumps(local)):
            return runpy.run_path(config.__file__)

    def test_demo_key_is_optional_and_environment_takes_precedence(self):
        self.assertEqual(self.load_config({})["SMARTY_DEMO_KEY"], "")
        self.assertEqual(self.load_config({})["SERPER_API_KEY"], "")
        local = {"smarty_demo_key": "from-file", "deepseek_base_url": "https://local.invalid/v1",
                 "serper_api_key": "serper-from-file"}
        loaded = self.load_config(local)
        self.assertEqual(loaded["SMARTY_DEMO_KEY"], "from-file")
        self.assertEqual(loaded["DEEPSEEK_BASE_URL"], local["deepseek_base_url"])
        self.assertEqual(loaded["SERPER_API_KEY"], "serper-from-file")
        override = self.load_config(local, SMARTY_DEMO_KEY="from-env",
                                    DEEPSEEK_BASE_URL="https://env.invalid/v1",
                                    SERPER_API_KEY="serper-from-env")
        self.assertEqual(override["SMARTY_DEMO_KEY"], "from-env")
        self.assertEqual(override["DEEPSEEK_BASE_URL"], "https://env.invalid/v1")
        self.assertEqual(override["SERPER_API_KEY"], "serper-from-env")

    def test_verifier_does_not_print_request_or_credentials(self):
        out = io.StringIO()
        with patch.multiple(config, PROXY_URL="https://proxy.invalid", SMARTY_AUTH_ID="sample-id",
                            SMARTY_AUTH_TOKEN="sample-token", DEEPSEEK_API_KEY="sample-key",
                            DEEPSEEK_BASE_URL="https://relay.invalid/v1"), \
                patch.object(sys, "argv", ["verify", "--smarty"]), \
                patch.object(verify, "client", side_effect=ValueError("sample-token https://relay.invalid")), \
                redirect_stdout(out):
            verify.main()
        self.assertIn("ValueError", out.getvalue())
        for value in ("proxy.invalid", "relay.invalid", "sample-key", "sample-id", "sample-token"):
            self.assertNotIn(value, out.getvalue())

    def test_http_errors_keep_status_without_request_url(self):
        req = httpx.Request("GET", "https://relay.invalid/?auth-token=sample-token")
        err = httpx.HTTPStatusError(str(req.url), request=req, response=httpx.Response(503, request=req))
        with patch.object(deepseek_client, "_post_chat", side_effect=err):
            with self.assertRaisesRegex(RuntimeError, "503") as raised:
                deepseek_client._chat_content([], 100)
        self.assertNotIn("relay.invalid", str(raised.exception))
        with patch.multiple(config, SMARTY_AUTH_ID="sample-id", SMARTY_AUTH_TOKEN="sample-token"), \
                patch.object(smarty.store, "smarty_cache_get", return_value=None), \
                patch.object(smarty.store, "quota_today", return_value=0), \
                patch.object(smarty, "_smarty_query", side_effect=err):
            for func in (smarty.standardize_address, smarty.verify_address):
                reply = func("123 Example St")
                self.assertEqual(reply["status"], "suspect")
                self.assertIn("503", reply["message"])
                self.assertNotIn("sample-token", reply["message"])
                self.assertNotIn("relay.invalid", reply["message"])
