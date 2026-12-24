"""仅模拟本地任务状态和浏览器打开操作，不连接任何服务。"""
import io
from pathlib import Path
import unittest
from unittest.mock import patch
from contextlib import redirect_stdout

from scripts import manual_verify as manual


class ManualVerifyTests(unittest.TestCase):
    def setUp(self):
        self.idle = dict(task_running=False, task_id="", recheck_running=False)
        self.service_fn = manual.service
        self.status = self.enterContext(patch.object(manual, "service", side_effect=lambda path="":
            dict(running=False) if path else self.idle))
        self.open = self.enterContext(patch.object(manual.webbrowser, "open_new_tab"))
        self.launch = self.enterContext(patch.object(manual.subprocess, "Popen"))
        self.exe = self.enterContext(patch.object(manual, "executable", return_value=Path("browser.exe")))
        self.free = self.enterContext(patch.object(manual, "available", return_value=True))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

    def test_both_list_modes_and_detail_lanes(self):
        for key in manual.DOMAINS:
            with self.subTest(key=key):
                if key in ("nai", "cimls"):
                    self.assertIsNone(manual.profile(key, "d"))
                    continue
                browser = "Edge" if key in ("loopnet", "cityfeet") else "Chrome"
                base = ("edge_profile_listings" if browser == "Edge" else
                        "chrome_profile" if key == "crexi" else "chrome_profile_feeds")
                for mode, suffix in (("s", "_p"), ("p", "_p_" + key),
                                     ("d", "" if key == "crexi" else "_d_" + key)):
                    self.assertEqual(manual.profile(key, mode), (browser, manual.ROOT / "data" / (base + suffix)))

    def test_project_open_only_has_profile_and_official_homepage(self):
        manual.open_site("loopnet", "d")
        self.exe.assert_called_once_with("Edge")
        expected = manual.ROOT / "data" / "edge_profile_listings_d_loopnet"
        self.launch.assert_called_once_with(["browser.exe", "--user-data-dir=" + str(expected),
                                             "--new-window", "https://www.loopnet.com/"])
        self.open.assert_not_called()

    def test_fails_closed_on_missing_busy_or_changing_status(self):
        for checks in ([{}], [dict(self.idle, task_running=True)], [dict(self.idle, recheck_running=True)],
                       [self.idle, {}], [self.idle, dict(running=True)],
                       [self.idle] + [dict(running=False)] * 3 + [dict(self.idle, task_id="new")]):
            self.status.side_effect = checks
            manual.open_site("crexi", "d")
            self.open.assert_called_with("https://www.crexi.com/")
        self.launch.assert_not_called()
        self.assertIn("不会同步", self.output.getvalue())

    def test_occupied_and_unavailable_profiles_fall_back(self):
        self.free.return_value = False
        manual.open_site("cbre", "p")
        self.free.side_effect = OSError()
        manual.open_site("officespace", "p")
        self.assertEqual(self.open.call_count, 2)
        self.launch.assert_not_called()

    def test_http_sources_have_no_shared_browser(self):
        for key, home in (("nai", "https://nainorcal.com/"), ("cimls", "https://www.cimls.com/")):
            manual.open_site(key, "d")
            self.open.assert_called_with(home)
        self.exe.assert_not_called()
        self.launch.assert_not_called()

    def test_only_local_status_and_no_redirects(self):
        with patch.object(manual, "HTTPConnection") as client:
            response = client.return_value.getresponse.return_value
            response.status = 302
            self.assertEqual(self.service_fn(), {})
            client.assert_called_once_with("127.0.0.1", 8000, timeout=3)
            client.return_value.request.assert_called_once_with("GET", "/api/status")
            response.read.assert_not_called()
            client.return_value.close.assert_called_once()

    def test_menu_distinguishes_status_and_ignores_injected_urls(self):
        rows = dict(loopnet=dict(list_issue="需要验证 https://invalid.example/"),
                    cbre=dict(detail_issue="HTTP 403"), officespace=dict(list_issue="HTTP 404"),
                    crexi=dict(listing="冷却中"))
        self.status.side_effect = [dict(task_running=True, source_status=dict(rows=rows)), {}]
        with patch("builtins.input", side_effect=["1", "0"]):
            manual.main()
        for text in ("未启用", "提示登录或验证", "访问受限，原因未确认", "404 页面不存在", "冷却中"):
            self.assertIn(text, self.output.getvalue())
        self.assertNotIn("invalid.example", self.output.getvalue())
        self.open.assert_called_once_with("https://www.loopnet.com/")
        self.launch.assert_not_called()
