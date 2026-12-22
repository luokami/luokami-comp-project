"""Maps 会话单元测试：全部 mock，不启动浏览器、不读取登录资料或访问网络。"""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import tests
from server import browser


class MapsBrowserTests(unittest.TestCase):
    def setUp(self):
        self.context = Mock()
        self.page = SimpleNamespace()
        self.context.new_page.return_value = self.page
        self.pw = Mock()
        self.pw.chromium.launch_persistent_context.return_value = self.context
        self.listing = Mock()
        self.extra = Mock()
        self.state = SimpleNamespace(pw=self.pw, context=self.listing,
                                     extra={"listings": self.extra}, ns="_w99", role="aux")
        self.enterContext(patch.object(browser, "_tls", self.state))
        self.enterContext(patch.object(browser.config, "CHROME_PROFILE_DIR", Path("project-data/chrome_profile")))
        self.exists = self.enterContext(patch.object(Path, "is_dir", return_value=True))
        self.enterContext(patch.object(browser, "_read_remaining", return_value=None))
        self.configure = self.enterContext(patch.object(browser.proxy_runtime, "configure_browser"))
        self.real_watch = browser._launch_watching_new_windows
        self.watch = self.enterContext(patch.object(browser, "_launch_watching_new_windows",
                                                    side_effect=lambda launch, directory: launch()))
        self.minimize = self.enterContext(patch.object(browser, "_minimize_context"))
        self.harden = self.enterContext(patch.object(browser, "_harden_context"))
        self.translate = self.enterContext(patch.object(browser, "block_translate"))
        self.launch_kw = self.enterContext(patch.object(browser, "_launch_kw"))
        self.kill = self.enterContext(patch.object(browser, "_kill_stale_profile_chrome"))
        self.sync = self.enterContext(patch.object(browser, "_sync_route"))
        self.start = self.enterContext(patch.object(browser, "_start_background_playwright", return_value=self.pw))
        self.enterContext(patch.object(browser, "_profile_registry", {"listing-profile"}))
        self.enterContext(patch.object(browser, "_pid_cache", {"listing-profile": {100}}))
        self.profile = Path("project-data/chrome_profile_maps_manual")

    def test_fixed_profile_ignores_worker_namespace_and_listing_context(self):
        for ns in ("_w99", "_w2", ""):
            self.state.ns = ns
            self.assertIs(browser.new_maps_page(), self.page)
            args, options = self.pw.chromium.launch_persistent_context.call_args
            self.assertEqual(args, (str(self.profile),))
            self.assertEqual(options["channel"], "chrome")
            self.assertIs(self.page._maps_owned_context, self.context)
            browser.close_maps_page(self.page)
        self.start.assert_not_called()
        self.sync.assert_not_called()
        self.listing.close.assert_not_called()
        self.extra.close.assert_not_called()
        self.pw.stop.assert_not_called()
        self.assertIs(self.state.context, self.listing)

    def test_default_browser_identity_and_graphics_are_not_overridden(self):
        browser.new_maps_page()
        options = self.pw.chromium.launch_persistent_context.call_args.kwargs
        self.assertFalse(options["headless"])
        self.assertEqual(options["locale"], "en-US")
        self.assertEqual(options["viewport"], browser.VIEWPORT)
        self.assertEqual(options["timeout"], 20000)
        self.assertNotIn("user_agent", options)
        self.assertNotIn("ignore_default_args", options)
        self.assertEqual(options["args"], [
            browser._BACKGROUND_WINDOW_ARGUMENT,
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-features=CalculateNativeWinOcclusion",
        ])
        self.harden.assert_not_called()
        self.translate.assert_not_called()
        self.launch_kw.assert_not_called()
        self.context.add_init_script.assert_not_called()
        self.configure.assert_called_once_with(options)

    def test_maps_page_bypasses_existing_offline_worker_without_clearing_login(self):
        browser.new_maps_page()
        self.context.new_cdp_session.assert_called_once_with(self.page)
        session = self.context.new_cdp_session.return_value
        from unittest.mock import call
        self.assertEqual(session.send.call_args_list, [
            call("Network.enable"),
            call("Network.setBypassServiceWorker", {"bypass": True}),
        ])
        self.assertIs(self.page._maps_cdp, session)
        self.context.clear_cookies.assert_not_called()
        self.context.clear_permissions.assert_not_called()

    def test_worker_bypass_failure_closes_context_and_does_not_fall_back(self):
        browser._profile_registry.add(str(self.profile))
        session = self.context.new_cdp_session.return_value
        session.send.side_effect = [None, RuntimeError("worker bypass failed")]
        with self.assertRaisesRegex(RuntimeError, "worker bypass failed"):
            browser.new_maps_page()
        self.context.close.assert_called_once()
        self.pw.chromium.launch_persistent_context.assert_called_once()
        self.assertNotIn(str(self.profile), browser._profile_registry)
        self.kill.assert_not_called()
        self.listing.close.assert_not_called()

    def test_starts_private_driver_only_if_thread_has_none(self):
        self.state.pw = None
        browser.new_maps_page()
        self.start.assert_called_once_with()
        self.assertIs(self.state.pw, self.pw)
        self.listing.close.assert_not_called()

    def test_budget_and_existing_proxy_configuration_are_preserved(self):
        def configure(options):
            options["proxy"] = {"server": "http://configured-route"}
        self.configure.side_effect = configure
        with patch.object(browser, "_read_remaining", return_value=2.5):
            browser.new_maps_page()
        options = self.pw.chromium.launch_persistent_context.call_args.kwargs
        self.assertEqual(options["timeout"], 2500)
        self.assertEqual(options["proxy"], {"server": "http://configured-route"})

    def test_missing_profile_does_not_create_anonymous_session(self):
        self.exists.return_value = False
        with self.assertRaisesRegex(RuntimeError, "手动登录"):
            browser.new_maps_page()
        self.start.assert_not_called()
        self.pw.chromium.launch_persistent_context.assert_not_called()

    def test_occupied_profile_never_kills_retries_or_falls_back(self):
        for message in ("Opening in existing browser session", "user data directory is already in use",
                        "Failed to create a ProcessSingleton for your profile directory",
                        "SingletonLock already exists"):
            with self.subTest(message=message):
                self.pw.chromium.launch_persistent_context.reset_mock()
                self.pw.chromium.launch_persistent_context.side_effect = RuntimeError(message)
                with self.assertRaisesRegex(RuntimeError, "请先关闭 Maps 专用 Chrome 窗口"):
                    browser.new_maps_page()
                self.pw.chromium.launch_persistent_context.assert_called_once()
        self.kill.assert_not_called()
        self.listing.close.assert_not_called()
        self.pw.stop.assert_not_called()

    def test_unrelated_launch_failure_keeps_original_reason_without_fallback(self):
        error = RuntimeError("Chrome is not installed")
        self.pw.chromium.launch_persistent_context.side_effect = error
        with self.assertRaises(RuntimeError) as raised:
            browser.new_maps_page()
        self.assertIs(raised.exception, error)
        self.pw.chromium.launch_persistent_context.assert_called_once()
        self.kill.assert_not_called()

    def test_launch_failure_unregisters_maps_only(self):
        browser._profile_registry.add(str(self.profile))
        browser._pid_cache[str(self.profile)] = {200}
        self.pw.chromium.launch_persistent_context.side_effect = RuntimeError("failed")
        with self.assertRaisesRegex(RuntimeError, "failed"):
            browser.new_maps_page()
        self.assertEqual(browser._profile_registry, {"listing-profile"})
        self.assertEqual(browser._pid_cache, {"listing-profile": {100}})

    def test_private_desktop_registration_is_removed_only_after_context_closes(self):
        self.watch.side_effect = self.real_watch
        with patch.object(browser, "_private_desktop", return_value=True), \
                patch.object(browser, "_note_profile") as note:
            browser.new_maps_page()
        note.assert_not_called()
        self.assertIn(str(self.profile), browser._profile_registry)
        browser._pid_cache[str(self.profile)] = {200}

        def close():
            self.assertIn(str(self.profile), browser._profile_registry)
            self.assertEqual(browser._pid_cache[str(self.profile)], {200})

        self.context.close.side_effect = close
        browser.close_maps_page(self.page)
        self.assertEqual(browser._profile_registry, {"listing-profile"})
        self.assertEqual(browser._pid_cache, {"listing-profile": {100}})

    def test_page_creation_failure_closes_context_and_unregisters_it(self):
        browser._profile_registry.add(str(self.profile))
        browser._pid_cache[str(self.profile)] = {200}
        self.context.new_page.side_effect = RuntimeError("new page failed")
        with self.assertRaisesRegex(RuntimeError, "new page failed"):
            browser.new_maps_page()
        self.context.close.assert_called_once()
        self.assertNotIn(str(self.profile), browser._profile_registry)
        self.assertNotIn(str(self.profile), browser._pid_cache)
        self.listing.close.assert_not_called()

    def test_page_creation_cleanup_failure_is_visible_and_keeps_registration(self):
        browser._profile_registry.add(str(self.profile))
        self.context.new_page.side_effect = RuntimeError("new page failed")
        self.context.close.side_effect = RuntimeError("context close failed")
        with self.assertRaisesRegex(RuntimeError, "专用浏览器关闭失败") as raised:
            browser.new_maps_page()
        self.assertEqual(str(raised.exception.__cause__), "context close failed")
        self.assertIn(str(self.profile), browser._profile_registry)

    def test_close_owns_context_not_listing_or_shared_driver_and_is_idempotent(self):
        browser.new_maps_page()
        browser._profile_registry.add(str(self.profile))
        browser._pid_cache[str(self.profile)] = {200}
        browser.close_maps_page(self.page)
        browser.close_maps_page(self.page)
        browser.close_maps_page(SimpleNamespace())
        self.context.close.assert_called_once()
        self.context.new_page.assert_called_once()
        self.assertIsNone(self.page._maps_owned_context)
        self.assertIsNone(self.page._maps_cdp)
        self.assertEqual(browser._profile_registry, {"listing-profile"})
        self.assertEqual(browser._pid_cache, {"listing-profile": {100}})
        self.listing.close.assert_not_called()
        self.extra.close.assert_not_called()
        self.pw.stop.assert_not_called()

    def test_close_failure_is_not_reported_as_release_and_can_be_retried(self):
        browser.new_maps_page()
        browser._profile_registry.add(str(self.profile))
        browser._pid_cache[str(self.profile)] = {200}
        self.context.close.side_effect = RuntimeError("context close failed")
        with self.assertRaisesRegex(RuntimeError, "context close failed"):
            browser.close_maps_page(self.page)
        self.assertIs(self.page._maps_owned_context, self.context)
        self.assertIn(str(self.profile), browser._profile_registry)
        self.assertIn(str(self.profile), browser._pid_cache)
        self.context.close.side_effect = None
        browser.close_maps_page(self.page)
        self.assertIsNone(self.page._maps_owned_context)
        self.assertNotIn(str(self.profile), browser._profile_registry)


if __name__ == "__main__":
    unittest.main()
