"""代理路由与真实队列的离线回归，不接触系统配置、外网和业务库。"""
import queue
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

import httpx

import tests
from tests import test_listing_pipeline as fixtures
from tests.test_backup_pipeline import _OfflineQueue
from tests.test_denied_pipeline import _result, _success
from server import browser, config, pipeline, proxy_runtime as p, store
from server.steps import streetview

OLD = "http://127.0.0.1:7890"
NEW = "http://127.0.0.1:10809"
OFFLINE = "net::ERR_PROXY_CONNECTION_FAILED"


def wait_for(predicate):
    end = time.monotonic() + 3
    while not predicate():
        if time.monotonic() >= end:
            raise AssertionError("timed out waiting for status")
        time.sleep(.01)


class RouteTests(unittest.TestCase):
    def test_email_batch_reuses_ready_route_and_waits_for_active_probe(self):
        self.assertTrue(p.check_once(reuse_ready=False, timeout=1))
        self.assertTrue(p.check_once(reuse_ready=True, timeout=1))
        self.probe.assert_called_once()
        with p.task(lambda: False, lambda *args: None):
            p._runtime.info["state"] = "checking"
            with patch.object(p, "wait_ready", return_value=True) as wait:
                self.assertTrue(p.check_once(timeout=1))
                wait.assert_called_once_with(timeout=1)

    def setUp(self):
        self.enterContext(patch.multiple(config, PROXY_MODE="auto", PROXY_URL=OLD, FILE_PROXY_URL=""))
        self.enterContext(patch.object(p, "_runtime", p._Runtime()))
        self.discover = self.enterContext(patch.object(p.proxy_discovery, "discover", return_value=[]))
        self.tun = self.enterContext(patch.object(p.proxy_discovery, "tun_active", return_value=True))
        self.probe = self.enterContext(patch.object(p, "_probe", return_value=True))
        self.enterContext(patch.object(browser, "_tls", threading.local()))

    def test_system_first_and_stale_env_does_not_hide_file(self):
        self.discover.return_value = [("系统代理", NEW), ("TUN", "tun")]
        self.assertTrue(p.check_once())
        self.assertEqual(p.url(), NEW)
        self.discover.return_value = []
        config.FILE_PROXY_URL = NEW
        self.probe.side_effect = lambda u: u == NEW
        self.assertTrue(p.check_once())
        self.assertEqual(p.url(), NEW)

    def test_tun_without_system_proxy_and_disconnect(self):
        self.discover.return_value = [("TUN", "tun")]
        self.assertTrue(p.check_once())
        options = {"args": []}
        p.configure_browser(options)
        self.assertEqual(options, {"args": ["--no-proxy-server"]})
        self.assertEqual(p.url(), "")
        self.assertEqual(p.status()["mode"], "tun")
        self.tun.return_value = False
        self.probe.return_value = False
        self.assertFalse(p.wait_ready())
        self.assertEqual(p.status()["state"], "error")

    def test_dead_system_port_falls_back_to_active_tun(self):
        self.discover.return_value = [("系统代理", OLD), ("TUN", "tun"), ("软件", NEW)]
        self.probe.side_effect = lambda raw: raw == ""
        self.assertTrue(p.check_once())
        self.assertEqual(p.status()["mode"], "tun")
        self.assertEqual([c.args[0] for c in self.probe.call_args_list], [OLD, ""])

    def test_manual_failure_does_not_try_other_sources(self):
        config.PROXY_MODE = "manual"
        self.probe.return_value = False
        self.assertFalse(p.check_once())
        self.discover.assert_not_called()
        self.probe.assert_called_once_with(OLD)

    def test_auto_port_detection_requires_https(self):
        config.PROXY_URL = ""
        self.discover.return_value = [("管理端口", OLD), ("本机软件", NEW)]
        self.probe.side_effect = lambda raw: raw == NEW
        self.assertTrue(p.check_once())
        self.assertEqual(p.url(), NEW)

    def test_no_implicit_direct_or_unverified_fallback(self):
        for value in ("", "direct", "tun", "socks5://127.0.0.1:1080"):
            config.PROXY_URL = value
            self.assertFalse(p.check_once())
        self.probe.assert_not_called()
        config.PROXY_MODE = "direct"
        self.assertTrue(p.check_once())
        self.probe.assert_called_once_with("")

    def test_manual_is_pinned_and_credentials_are_private(self):
        config.PROXY_MODE = "manual"
        config.PROXY_URL = "http://proxy-user:p%40ss@localhost:8888"
        self.assertTrue(p.check_once())
        self.discover.assert_not_called()
        self.assertNotIn("proxy-user", str(p.status()))
        self.assertNotIn("p%40ss", str(p.status()))
        options = {"args": []}
        p.configure_browser(options)
        self.assertEqual(options["proxy"]["password"], "p@ss")
        self.assertEqual(options["proxy"]["server"], "http://localhost:8888")

    def test_single_detection_and_cancellable_wait(self):
        stop, entered, release = threading.Event(), threading.Event(), threading.Event()
        def probe(raw):
            entered.set()
            release.wait(2)
            return False
        self.probe.side_effect = probe
        results = []
        def run():
            with p.task(stop.is_set, Mock()) as ready:
                results.append(ready)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(entered.wait(2))
        for _ in range(10):
            p.request_recheck()
        release.set()
        wait_for(lambda: p.status()["state"] == "waiting")
        self.assertGreater(p.status()["retry_at"], time.time())
        stop.set()
        thread.join(2)
        self.assertEqual(results, [False])
        self.probe.assert_called_once()
        self.assertEqual(p.status()["state"], "error")

    def test_automatic_retry_and_stale_context_replacement(self):
        self.enterContext(patch.object(p, "RETRY_SECONDS", .02))
        self.discover.side_effect = [[], [], [("系统代理", NEW)]]
        self.probe.side_effect = [True, False, True]
        with p.task(lambda: False, Mock()):
            browser._sync_route()
            ctx = browser._state().context = Mock()
            version = p.generation()
            self.assertTrue(p.recover(OFFLINE, version))
            self.assertTrue(p.recover(OFFLINE, version))
            browser._sync_route()
            ctx.close.assert_called_once()
            self.assertEqual(p.url(), NEW)
            self.assertEqual(self.discover.call_count, 3)

    def test_repeated_site_reset_returns_failure_after_one_retry(self):
        result = {"status": "fail", "message": "net::ERR_CONNECTION_RESET at https://example.org/?sk=private",
                  "retryable": True}
        read = Mock(return_value=result)
        with p.task(lambda: False, Mock()):
            failure = browser.read_with_recovery(read)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(failure["message"], "站点连接失败（net::ERR_CONNECTION_RESET）")
        self.assertNotIn("private", failure["message"])
        self.assertFalse(failure["retryable"])

    def test_http_block_never_replayed(self):
        def read():
            browser.note_navigation_error(RuntimeError(OFFLINE))
            return {"status": "fail", "blocked": True, "message": "HTTP 403"}
        with p.task(lambda: False, Mock()):
            self.assertTrue(browser.read_with_recovery(read)["blocked"])
            self.probe.assert_called_once()

    def test_street_photos_can_retry_without_repeating_ai(self):
        with p.task(lambda: False, Mock()), \
                patch.object(streetview, "_read_maps", side_effect=[RuntimeError(OFFLINE), ["a.png"]]), \
                patch.object(streetview, "_select_views", return_value=(["selected.png"], [])) as select, \
                patch.object(streetview.deepseek_client, "compare_images", return_value={"conclusion": "pass", "valid_views": [1]}) as ai:
            result = streetview.check_street_view("test", photos=["b.png"])
            self.assertEqual(result["status"], "pass")
            ai.assert_called_once()
            select.assert_called_once_with(["a.png"], [1])


class ProxyQueueTests(unittest.TestCase):
    def setUp(self):
        fixtures.ListingPipelineTests.setUp(self)
        self.enterContext(patch.object(pipeline, "queue", SimpleNamespace(
            Queue=_OfflineQueue, Empty=queue.Empty, Full=queue.Full)))
        self.enterContext(patch.multiple(config, PROXY_MODE="auto", PROXY_URL="", FILE_PROXY_URL=""))
        self.enterContext(patch.object(p, "_runtime", p._Runtime()))
        self.enterContext(patch.object(p, "_probe", return_value=True))
        self.discover = self.enterContext(patch.object(p.proxy_discovery, "discover",
                                                      side_effect=[[("系统代理", OLD)], [("系统代理", NEW)]]))

    def run_source(self, source):
        runner = pipeline.TaskRunner("proxy-test", {
            "city": "Birmingham", "state": "AL", "price_min": 500, "price_max": 2000,
            "source": source, "workers": 1, "target": 5})
        with patch.object(pipeline.feed_of(source)[0], "fetch_broker_info", return_value={}):
            runner.run(check_network=True)
        logs = "\n".join(e.get("message", "") for e in runner.history)
        self.assertNotIn("Traceback", logs)
        self.assertNotIn("读取异常", logs)
        return store.page_seen_set(store.page_key("Birmingham", "AL", 500, 2000, source=source))

    def test_crexi_retries_same_page_never_consumes_failure(self):
        calls = []
        results = iter([_result("fail", OFFLINE), _success("crexi", 201),
                        _result("fail", "HTTP 403", blocked=True)])
        def read(*args, page, **kwargs):
            calls.append((page, p.url()))
            return next(results)
        with patch.object(pipeline.crexi, "search_candidates", side_effect=read):
            self.assertEqual(self.run_source("crexi"), {1})
        self.assertEqual(calls, [(1, OLD), (1, NEW), (2, NEW)])
        self.assertEqual(len(store.list_records()), 1)

    def test_stop_during_outage_does_not_consume_page(self):
        self.discover.side_effect = [[("系统代理", OLD)], []]
        runner = pipeline.TaskRunner("offline-stop", {
            "city": "Birmingham", "state": "AL", "price_min": 500, "price_max": 2000,
            "source": "crexi", "workers": 2, "target": 5})
        with patch.object(pipeline.crexi, "search_candidates", return_value=_result("fail", OFFLINE)) as read:
            thread = threading.Thread(target=runner.run, kwargs={"check_network": True}, daemon=True)
            thread.start()
            try:
                wait_for(lambda: p.status()["state"] == "waiting")
            finally:
                runner.stopped = True
                thread.join(3)
            self.assertFalse(thread.is_alive())
            read.assert_called_once()
        self.assertEqual(store.page_seen_set(store.page_key("Birmingham", "AL", 500, 2000, source="crexi")), set())
        self.assertNotIn("候选已用尽", str(runner.history))

    def test_scroll_reopens_at_interrupted_page(self):
        first = _success("commercialsearch", 201)
        second = dict(_success("commercialsearch", 202), last_page=True)
        first["last_page"] = False
        def pages(*args, **kwargs):
            yield first
            yield _result("fail", OFFLINE) if p.url() == OLD else second
        with patch.object(pipeline.commercialsearch, "search_pages", side_effect=pages) as reader:
            self.assertEqual(self.run_source("commercialsearch"), {1, 2})
            self.assertEqual(reader.call_count, 2)
        self.assertEqual(len(store.list_records()), 2)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(p, "PROBE_RETRY_DELAY", 0))

    @staticmethod
    def _client_factory(side_effects):
        events = iter(side_effects)
        clients = []

        def make_client(**kwargs):
            client = MagicMock()
            client.__enter__.return_value = client
            client.__exit__.return_value = False

            def stream(method, target):
                event = next(events)
                if isinstance(event, BaseException):
                    raise event
                resp = MagicMock()
                resp.__enter__.return_value = SimpleNamespace(status_code=event)
                resp.__exit__.return_value = False
                return resp

            client.stream.side_effect = stream
            clients.append((kwargs, client))
            return client

        return make_client, clients

    def test_transient_timeout_recovers_on_second_round(self):
        make_client, clients = self._client_factory([
            httpx.ConnectTimeout("t1"),
            httpx.ConnectTimeout("t2"),
            204,
        ])
        with patch.object(p.httpx, "Client", side_effect=make_client) as factory:
            self.assertTrue(p._probe(NEW))
        self.assertEqual(factory.call_count, 2)
        self.assertEqual(clients[0][0], {"proxy": NEW, "trust_env": False, "timeout": p.PROBE_TIMEOUTS[0]})
        self.assertEqual(clients[1][0], {"proxy": NEW, "trust_env": False, "timeout": p.PROBE_TIMEOUTS[1]})

    def test_connection_refused_fails_fast_without_retry(self):
        make_client, clients = self._client_factory([
            httpx.ConnectError("[WinError 10061] connection refused"),
        ])
        with patch.object(p.httpx, "Client", side_effect=make_client):
            self.assertFalse(p._probe(OLD))
        self.assertEqual(len(clients), 1)
        self.assertEqual(clients[0][1].stream.call_count, 1)

    def test_non_proxy_control_port_405_fails_fast(self):
        make_client, clients = self._client_factory([
            httpx.ProxyError("405 Method Not Allowed"),
        ])
        with patch.object(p.httpx, "Client", side_effect=make_client):
            self.assertFalse(p._probe(OLD))
        self.assertEqual(len(clients), 1)
        self.assertEqual(clients[0][1].stream.call_count, 1)

    def test_proxy_403_tries_next_target(self):
        for message in ("403 Forbidden", "403 Unsupported target", "403 Proxy authentication required"):
            for status in (200, 204):
                with self.subTest(message=message, status=status):
                    make_client, clients = self._client_factory([
                        httpx.ProxyError(message), status,
                    ])
                    with patch.object(p.httpx, "Client", side_effect=make_client):
                        self.assertTrue(p._probe(OLD))
                    self.assertEqual(len(clients), 1)
                    self.assertEqual(clients[0][1].stream.call_args_list, [
                        call("GET", target) for target in p.PROBE_TARGETS
                    ])

    def test_all_targets_proxy_403_fail_after_bounded_retries(self):
        make_client, clients = self._client_factory([
            httpx.ProxyError("403 Forbidden") for _ in range(4)
        ])
        with patch.object(p.httpx, "Client", side_effect=make_client):
            self.assertFalse(p._probe(OLD))
        self.assertEqual(len(clients), 2)
        self.assertEqual([client.stream.call_count for _, client in clients], [2, 2])

    def test_proxy_authentication_407_still_fails_fast(self):
        make_client, clients = self._client_factory([
            httpx.ProxyError("407 Proxy Authentication Required"),
        ])
        with patch.object(p.httpx, "Client", side_effect=make_client):
            self.assertFalse(p._probe(OLD))
        self.assertEqual(len(clients), 1)
        self.assertEqual(clients[0][1].stream.call_count, 1)

    def test_transient_proxy_502_retries_and_succeeds(self):
        make_client, clients = self._client_factory([
            httpx.ProxyError("502 Bad Gateway"),
            httpx.ConnectError("WinError 10054"),
            200,
        ])
        with patch.object(p.httpx, "Client", side_effect=make_client) as factory:
            self.assertTrue(p._probe(OLD))
        self.assertEqual(factory.call_count, 2)
        self.assertEqual(clients[0][1].stream.call_count, 2)
        self.assertEqual(clients[1][1].stream.call_count, 1)

    def test_invalid_proxy_value_error_fails_fast(self):
        with patch.object(p.httpx, "Client", side_effect=ValueError("invalid proxy")) as factory:
            self.assertFalse(p._probe("bad"))
        factory.assert_called_once()
