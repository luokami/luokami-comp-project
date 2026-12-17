"""一个服务进程共用一条已验证的网络路径。检测线程不接触 Playwright 对象。"""
import threading
import time
from contextlib import contextmanager
from urllib.parse import unquote, urlsplit

import httpx

from . import config, proxy_discovery

RETRY_SECONDS = 30
_NETWORK_ERRORS = (
    "ERR_PROXY_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED",
    "ERR_NO_SUPPORTED_PROXIES", "ERR_PROXY_AUTH", "ERR_SOCKS_CONNECTION_FAILED",
    "ERR_INTERNET_DISCONNECTED", "ERR_NETWORK_CHANGED", "ERR_NAME_NOT_RESOLVED",
    "ERR_CONNECTION_REFUSED", "ERR_CONNECTION_RESET", "ERR_CONNECTION_CLOSED",
    "ERR_CONNECTION_TIMED_OUT", "ERR_TIMED_OUT",
)


def network_error(error):
    return isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError)) or any(
        code in str(error) for code in _NETWORK_ERRORS)


def _parse(raw):
    parsed = urlsplit(raw)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or not parsed.port
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("代理地址格式无效")
    host = parsed.hostname
    server = f"{parsed.scheme}://{'[' + host + ']' if ':' in host else host}:{parsed.port}"
    options = {"server": server}
    if parsed.username is not None:
        options.update(username=unquote(parsed.username), password=unquote(parsed.password or ""))
    return options


def _probe(raw):
    # 只访问固定的公开 HTTPS 资源，校验证书。不可用 TCP 通断代替代理协议验证。
    try:
        with httpx.Client(proxy=raw or None, trust_env=False, timeout=3.0) as client:
            for target in ("https://www.google.com/generate_204", "https://www.microsoft.com/robots.txt"):
                try:
                    with client.stream("GET", target) as response:
                        if response.status_code in (200, 204):
                            return True
                except (httpx.ConnectError, httpx.ProxyError) as exc:
                    if "refused" in str(exc).lower() or "10061" in str(exc):
                        break
                except httpx.HTTPError:
                    continue
    except (httpx.HTTPError, ValueError, OSError):
        pass
    return False


def _select():
    mode = config.PROXY_MODE
    if mode == "direct":
        candidates = [("手动直连", "direct")]
    elif mode == "manual":
        candidates = [("手动指定", config.PROXY_URL)]
    elif mode == "tun":
        candidates = [("指定 TUN", "tun")]
    elif mode == "auto":
        try:
            candidates = list(proxy_discovery.discover())
        except Exception:
            candidates = []
        # 配置中的普通文本不能充当发现模块给出的 TUN 标记。
        candidates.extend((source, raw) for source, raw in
                          (("项目代理", config.PROXY_URL), ("配置文件", config.FILE_PROXY_URL))
                          if raw.strip() != "tun")
    else:
        return None, "代理模式无效，请检查 PROXY_MODE 或 proxy_mode"

    tried = set()
    for source, raw in candidates:
        raw = raw.strip()
        if not raw or raw in tried:
            continue
        tried.add(raw)
        if raw == "tun" and mode in ("tun", "auto"):
            if not proxy_discovery.tun_active():
                continue
            selected, raw, address = "tun", "", "TUN 虚拟网卡"
        elif raw == "direct" and mode == "direct":
            selected, raw, address = "direct", "", "直连"
        else:
            try:
                address = _parse(raw)["server"]
            except ValueError:
                continue
            selected = mode
        if _probe(raw) and (selected != "tun" or proxy_discovery.tun_active()):
            return (selected, source, address, raw), "HTTPS 联网验证通过"
    if mode == "tun":
        return None, "未发现可用的 TUN 路由或 HTTPS 验证失败"
    if mode == "direct":
        return None, "直连 HTTPS 验证失败"
    if mode == "manual":
        return None, "指定代理不可用，请检查地址、端口和 HTTP 代理服务"
    return None, ("代理或 TUN 验证未通过，请检查代理端口和网络" if tried
                  else "未发现本机代理或活动 TUN，请开启代理客户端")


class _Runtime:
    def __init__(self):
        self.cv = threading.Condition()
        self.route = None
        self.version = 0
        self.cancel = self.emit = None
        self.info = dict(state="idle", mode=config.PROXY_MODE, source="", address="",
                         message="开始采集时自动检测", checked_at=0, retry_at=0)

    def start_check(self):
        # 在 cv 内调用。并发工人和面板点击共享一次检测。
        if self.info["state"] == "checking":
            return
        self.info.update(state="checking", message="正在识别代理并验证 HTTPS", retry_at=0)
        threading.Thread(target=self.check, daemon=True, name="proxy-check").start()

    def check(self):
        try:
            route, message = _select()
        except Exception:
            route, message = None, "网络检测异常，请检查代理及系统网络设置"
        with self.cv:
            now = time.time()
            active = self.cancel is not None and not self.cancel()
            if route:
                if self.route != route:
                    self.version += 1
                self.route = route
                mode, source, address, _ = route
                self.info.update(state="ready", mode=mode, source=source, address=address,
                                 message=message, checked_at=now, retry_at=0)
                log = f"网络验证通过，使用{source}（{address}）"
            else:
                if self.route:
                    self.version += 1
                self.route = None
                self.info.update(state="waiting" if active else "error", mode=config.PROXY_MODE,
                                 source="", address="", message=message, checked_at=now,
                                 retry_at=now + RETRY_SECONDS if active else 0)
                log = f"{message}，暂停采集，{RETRY_SECONDS} 秒后自动重试"
            self.cv.notify_all()
            emit = self.emit if active else None
        if emit:
            emit(log, "info" if route else "warn")

    def wait(self):
        with self.cv:
            while True:
                if self.cancel is not None and self.cancel():
                    return False
                state = self.info["state"]
                if state == "ready":
                    if self.route[0] != "tun" or proxy_discovery.tun_active():
                        return True
                    self.start_check()
                elif state == "idle":
                    return self.cancel is None
                elif state in ("waiting", "error"):
                    if self.cancel is None:
                        return False
                    if time.time() >= self.info["retry_at"]:
                        self.start_check()
                self.cv.wait(0.25)


_runtime = _Runtime()


def status():
    with _runtime.cv:
        return _runtime.info.copy()


def request_recheck():
    with _runtime.cv:
        _runtime.start_check()


def check_once():
    """独立工具在没有主任务时主动检测一次，不进入自动重试循环。"""
    with _runtime.cv:
        if _runtime.cancel is None:
            _runtime.start_check()
        else:
            return _runtime.info["state"] == "ready"
    return wait_ready()


def wait_ready():
    return _runtime.wait()


def generation():
    return _runtime.version


def url():
    with _runtime.cv:
        if _runtime.route:
            return _runtime.route[3]
        if _runtime.info["state"] == "idle":
            return config.PROXY_URL
        raise httpx.ConnectError("网络路径尚未通过验证")


def configure_browser(options):
    raw = url()
    if raw:
        options["proxy"] = _parse(raw)
    elif status()["mode"] in ("tun", "direct"):
        # 即便 WinINET 有上次客户端残留的端口，也按已验证的系统路由走。
        options["args"].append("--no-proxy-server")


@contextmanager
def task(cancel, emit):
    with _runtime.cv:
        _runtime.cancel, _runtime.emit = cancel, emit
        _runtime.start_check()
    try:
        yield wait_ready()
    finally:
        with _runtime.cv:
            _runtime.cancel = _runtime.emit = None
            if _runtime.info["state"] == "waiting":
                _runtime.info.update(state="error", retry_at=0)
            _runtime.cv.notify_all()


def recover(error, generation):
    """只恢复连接故障。HTTP 拒绝、配额、业务错误不切换网络。"""
    if not network_error(error):
        return False
    with _runtime.cv:
        if _runtime.cancel is None or _runtime.cancel():
            return False
        if _runtime.version == generation and _runtime.info["state"] == "ready":
            _runtime.start_check()
    return wait_ready()


def run_connected(fn):
    """只重试尚未建立连接的请求，不能重放已经发出的计费请求。"""
    if not wait_ready():
        raise httpx.ConnectError("任务已停止或网络未就绪")
    version = generation()
    try:
        return fn()
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError) as exc:
        if not recover(exc, version):
            raise
    return fn()
