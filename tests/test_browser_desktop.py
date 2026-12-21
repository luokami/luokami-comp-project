"""后台驱动测试不创建真实桌面，不启动浏览器或访问网络。"""
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import tests
from server import browser, browser_driver

try:
    from playwright._impl import transport
except ImportError:
    from playwright._impl import _transport as transport


class BrowserDesktopTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(browser.sys, "platform", "win32"))
        self.original = self.enterContext(patch.object(transport, "compute_driver_executable",
                                                        return_value=("node", "cli")))
        self.start = self.enterContext(patch.object(browser, "sync_playwright")).return_value.start

    def test_only_project_owner_thread_uses_isolated_driver(self):
        commands = []

        def launch():
            commands.append(transport.compute_driver_executable())
            other = threading.Thread(target=lambda: commands.append(transport.compute_driver_executable()))
            other.start()
            other.join(2)
            return SimpleNamespace()

        self.start.side_effect = launch
        pw = browser._start_background_playwright()
        self.assertTrue(pw._private_desktop)
        self.assertEqual(commands, [(sys.executable, str(Path(browser_driver.__file__))), ("node", "cli")])
        self.assertIs(transport.compute_driver_executable, self.original)

    def test_launch_failure_restores_login_driver(self):
        self.start.side_effect = RuntimeError("no desktop")
        with self.assertRaisesRegex(RuntimeError, "no desktop"):
            browser._start_background_playwright()
        self.assertIs(transport.compute_driver_executable, self.original)

    def test_unknown_playwright_launch_path_stops_before_any_window(self):
        with self.assertRaisesRegex(RuntimeError, "独立桌面"):
            browser._start_background_playwright()
        self.start.return_value.stop.assert_called_once()
        self.assertIs(transport.compute_driver_executable, self.original)

    def test_private_desktop_does_not_scan_visible_windows(self):
        ctx = SimpleNamespace()
        state = SimpleNamespace(pw=SimpleNamespace(_private_desktop=True))
        with patch.object(browser, "_tls", state), patch.object(browser, "_profile_registry", set()), \
             patch.object(browser, "_note_profile") as watch, patch.object(browser, "_profile_pids") as scan:
            self.assertIs(browser._launch_watching_new_windows(lambda: ctx, "worker"), ctx)
            browser._minimize_context(ctx, "worker")
            browser._hide_edge_context(ctx, "worker")
            self.assertIn("worker", browser._profile_registry)
            watch.assert_not_called()
            scan.assert_not_called()

    def test_cleanup_requires_background_flag_even_when_login_shares_profile(self):
        with patch.object(browser, "_profile_registry", {"worker"}), \
             patch.object(browser.subprocess, "CREATE_NO_WINDOW", 0, create=True), \
             patch.object(browser.subprocess, "run") as run, patch.object(browser.time, "sleep"):
            browser._kill_stale_profile_chrome("worker")
            browser.force_kill_all()
        self.assertEqual(run.call_count, 2)
        for entry in run.call_args_list:
            command = entry.args[0][-1]
            self.assertIn(browser._profile_pattern("worker"), command)
            self.assertIn(browser._BACKGROUND_WINDOW_PATTERN, command)

    def test_driver_creation_failure_closes_private_desktop(self):
        fake = Mock()
        fake.CreateDesktopW.return_value = 123
        fake.GetStdHandle.return_value = 456
        fake.CreateProcessW.return_value = 0
        with patch("playwright._impl._driver.compute_driver_executable", return_value=("node", "cli")), \
             patch.object(browser_driver.ctypes, "WinDLL", return_value=fake, create=True), \
             patch.object(browser_driver.ctypes, "WinError", return_value=OSError("driver failed"), create=True), \
             patch.object(browser_driver.ctypes, "get_last_error", return_value=5, create=True), \
             patch.object(browser_driver.subprocess, "STARTF_USESTDHANDLES", 256, create=True), \
             patch.object(browser_driver.subprocess, "STARTF_USESHOWWINDOW", 1, create=True), \
             patch.object(browser_driver.subprocess, "SW_HIDE", 0, create=True), \
             patch.object(browser_driver.subprocess, "CREATE_NO_WINDOW", 0, create=True):
            with self.assertRaisesRegex(OSError, "driver failed"):
                browser_driver._run_driver()
        self.assertEqual(fake.CloseDesktop.call_args.args[0].value, 123)
        fake.SwitchDesktop.assert_not_called()
