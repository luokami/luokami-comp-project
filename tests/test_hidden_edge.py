import unittest
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import tests
from server import browser


class HiddenEdgeTests(unittest.TestCase):
    def test_quoted_personal_profile_with_same_prefix_is_excluded(self):
        profile = "D:/project/data/test_edge"
        pattern = re.compile(browser._profile_pattern(profile))
        for fmt in ('--user-data-dir="{}"', '"--user-data-dir={}"'):
            self.assertTrue(pattern.search(fmt.format(profile)))
            self.assertFalse(pattern.search(fmt.format(profile+" personal")))

    def test_only_matching_project_edge_is_registered_and_hidden(self):
        ctx = SimpleNamespace(on=Mock())
        with patch.object(browser, "_note_profile") as note, \
             patch.object(browser, "_profile_pids", return_value={42}) as pids, \
             patch.object(browser, "_minimize_chrome_window") as hide, \
             patch.object(browser, "_pid_cache", {}):
            browser._hide_edge_context(ctx, "D:/project/data/test_edge")
            pids.assert_called_once_with("D:/project/data/test_edge")
            hide.assert_called_with({42})
            note.assert_called_once()
            ctx.on.call_args.args[1](None)
            hide.assert_called_with({42})
            browser._hide_edge_context(ctx, "D:/project/data/test_edge")
            pids.assert_called_once()

    def test_pid_scan_contains_edge_and_uses_exact_profile_path(self):
        profile = "D:/project/data/test_edge"
        background = browser._BACKGROUND_WINDOW_ARGUMENT
        output = f"42|msedge.exe --user-data-dir=D:/project/data/test_edge {background}\n" \
                 f"99|msedge.exe --user-data-dir=D:/personal {background}\n" \
                 f"98|chrome.exe --user-data-dir=D:/project/data/test_edge_other {background}\n" \
                 "97|chrome.exe --user-data-dir=D:/project/data/test_edge\n" \
                 "96|chrome.exe --user-data-dir=D:/project/data/test_edge --window-position=-32000,-320000\n"
        with patch.object(browser, "_profile_registry", {profile}), \
             patch.object(browser.subprocess, "CREATE_NO_WINDOW", 0, create=True), \
             patch.object(browser.subprocess, "run", return_value=SimpleNamespace(stdout=output)) as command:
            self.assertEqual(browser._all_profile_pids(), {profile:{42}})
            self.assertIn("msedge.exe", command.call_args.args[0][-1])

    def test_edge_launch_suppresses_window_before_launch_returns(self):
        launch = Mock(return_value=SimpleNamespace(on=Mock(), new_page=Mock()))
        st = SimpleNamespace(pw=SimpleNamespace(chromium=SimpleNamespace(
            launch_persistent_context=launch)), extra=None)
        with patch.object(browser, "_tls", st), \
             patch.object(browser, "_sync_route", return_value=0), \
             patch.object(browser.config, "CHROME_PROFILE_DIR", Path("data/chrome_profile")), \
             patch.object(browser, "_launch_watching_new_windows",
                          side_effect=lambda fn, profile: fn()) as watch, \
             patch.object(browser, "_hide_edge_context") as hide, \
             patch.object(browser, "_minimize_chrome_window"):
            browser.new_page_in("edge_profile_listings", standard_edge=True)
        watch.assert_called_once()
        hide.assert_called_once()
        self.assertEqual(launch.call_args.kwargs["channel"], "msedge")

    def test_hide_notifies_shell_before_changing_window_style(self):
        user32 = Mock()
        user32.GetWindowLongW.return_value = browser._WS_EX_APPWINDOW
        with patch.object(browser.ctypes, "windll", SimpleNamespace(user32=user32), create=True):
            browser._suppress_windows([42])
        names = [call[0] for call in user32.mock_calls]
        self.assertLess(names.index("ShowWindow"), names.index("SetWindowLongW"))
        user32.ShowWindow.assert_any_call(42, 0)
        info = user32.FlashWindowEx.call_args.args[0]._obj
        self.assertEqual((info.hwnd, info.dwFlags), (42, 0))
        style = user32.SetWindowLongW.call_args.args[2]
        self.assertTrue(style & browser._WS_EX_TOOLWINDOW)
        self.assertFalse(style & browser._WS_EX_APPWINDOW)

    def test_failed_process_scan_preserves_watchdog_cache(self):
        cache = {"project": {42}}
        with patch.object(browser, "_profile_registry", {"project"}), \
             patch.object(browser, "_pid_cache", cache), \
             patch.object(browser.subprocess, "run", return_value=SimpleNamespace(stdout="", returncode=1)), \
             patch.object(browser.subprocess, "CREATE_NO_WINDOW", 0, create=True):
            with self.assertRaises(RuntimeError):
                browser._refresh_profile_pids()
        self.assertEqual(cache, {"project": {42}})

    def test_slow_scan_does_not_overwrite_newly_registered_pids(self):
        cache = {"project": {42}}
        def scan():
            cache["project"] = {43}
            cache["new"] = {44}
            return {}
        with patch.object(browser, "_profile_registry", {"project"}), \
             patch.object(browser, "_pid_cache", cache), \
             patch.object(browser, "_all_profile_pids", side_effect=scan):
            browser._refresh_profile_pids()
        self.assertEqual(cache, {"project": {43}, "new": {44}})

    def test_successful_empty_scan_releases_stale_pids(self):
        cache = {"project": {42}}
        with patch.object(browser, "_profile_registry", {"project"}), \
             patch.object(browser, "_pid_cache", cache), \
             patch.object(browser, "_all_profile_pids", return_value={}):
            browser._refresh_profile_pids()
        self.assertEqual(cache, {"project": set()})

    def test_chrome_pids_are_immediately_available_to_watchdog(self):
        ctx = SimpleNamespace(on=Mock())
        cache = {}
        with patch.object(browser, "_note_profile"), \
             patch.object(browser, "_profile_pids", return_value={42}), \
             patch.object(browser, "_minimize_chrome_window") as hide, \
             patch.object(browser.threading, "Thread") as thread, \
             patch.object(browser, "_pid_cache", cache):
            browser._minimize_context(ctx, "project")
        self.assertEqual(cache, {"project": {42}})
        hide.assert_called_once_with({42})
        thread.assert_not_called()  # 不再为每次开页启动按出生时间猜归属的线程。

    def test_launch_only_suppresses_exact_profile_pids(self):
        event = Mock()
        event.is_set.side_effect = [False, False, True]
        def thread(*, target, **kwargs):
            return SimpleNamespace(start=target)
        with patch.object(browser, "_note_profile"), \
             patch.object(browser.ctypes, "windll", Mock(), create=True), \
             patch.object(browser.threading, "Event", return_value=event), \
             patch.object(browser.threading, "Thread", side_effect=thread), \
             patch.object(browser, "_profile_pids", return_value={42}) as lookup, \
             patch.object(browser, "_minimize_chrome_window") as hide, \
             patch.object(browser, "_chrome_windows") as all_windows, \
             patch.object(browser, "_pid_cache", {}):
            self.assertEqual(browser._launch_watching_new_windows(lambda: "ok", "project"), "ok")
        lookup.assert_called_once_with("project")
        hide.assert_called_once_with({42})
        all_windows.assert_not_called()

    def test_late_launch_query_does_not_replace_finished_launch_cache(self):
        event = Mock()
        event.is_set.side_effect = [False, True, True]
        cache = {"project": {43}}
        def thread(*, target, **kwargs):
            return SimpleNamespace(start=target)
        with patch.object(browser, "_note_profile"), \
             patch.object(browser.ctypes, "windll", Mock(), create=True), \
             patch.object(browser.threading, "Event", return_value=event), \
             patch.object(browser.threading, "Thread", side_effect=thread), \
             patch.object(browser, "_profile_pids", return_value={42}), \
             patch.object(browser, "_minimize_chrome_window") as hide, \
             patch.object(browser, "_pid_cache", cache):
            browser._launch_watching_new_windows(lambda: "ok", "project")
        self.assertEqual(cache, {"project": {43}})
        hide.assert_not_called()

    def test_failed_edge_query_preserves_existing_cache_and_page_uses_latest(self):
        ctx = SimpleNamespace(on=Mock())
        cache = {"project": {43}}
        with patch.object(browser, "_note_profile"), \
             patch.object(browser, "_profile_pids", return_value=set()), \
             patch.object(browser, "_minimize_chrome_window") as hide, \
             patch.object(browser, "_pid_cache", cache):
            browser._hide_edge_context(ctx, "project")
            hide.assert_called_with({43})
            cache["project"] = {44}
            ctx.on.call_args.args[1](None)
            hide.assert_called_with({44})
