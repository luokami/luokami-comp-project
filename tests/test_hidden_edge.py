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
        output = "42|msedge.exe --user-data-dir=D:/project/data/test_edge\n" \
                 "99|msedge.exe --user-data-dir=D:/personal\n" \
                 "98|chrome.exe --user-data-dir=D:/project/data/test_edge_other\n"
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
                          side_effect=lambda fn: fn()) as watch, \
             patch.object(browser, "_hide_edge_context") as hide, \
             patch.object(browser, "_minimize_chrome_window"):
            browser.new_page_in("edge_profile_listings", standard_edge=True)
        watch.assert_called_once()
        hide.assert_called_once()
        self.assertEqual(launch.call_args.kwargs["channel"], "msedge")
