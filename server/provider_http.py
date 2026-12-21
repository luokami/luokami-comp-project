"""API 专用暖连接；目标故障不重置其他采集工人的网络。"""
import re
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

import httpx

from . import config, proxy_discovery, proxy_runtime


class TargetConnectError(httpx.ConnectError):
    """业务请求未发送，允许在原有次数预算内重建目标连接。"""


def retryable_connect(exc):
    if "CERTIFICATE_VERIFY_FAILED" in str(exc).upper():
        return False
    if isinstance(exc, httpx.ProxyError):
        return not re.match(r"^\s*[45]\d\d\b", str(exc)) and not proxy_runtime._permanent_probe_error(exc)
    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))


def _origin(endpoint):
    parsed = urlsplit(endpoint)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("API 必须使用不含内嵌凭据的 HTTPS 地址")
    host = parsed.hostname
    authority = f"[{host}]" if ":" in host else host
    if parsed.port:
        authority += f":{parsed.port}"
    return "https://" + authority


class _Pool:
    def __init__(self):
        self.entries = {}
        self.prefer_tun = set()

    def close(self):
        for entry in self.entries.values():
            try:
                entry["client"].close()
            except Exception:
                pass
        self.entries.clear()
        self.prefer_tun.clear()

    def __del__(self):
        self.close()


_local = threading.local()


def _pool():
    if not hasattr(_local, "pool"):
        _local.pool = _Pool()
    return _local.pool


def clear():
    """释放当前工人连接；不关闭其他线程正在使用的连接。"""
    _pool().close()


def _signature():
    return proxy_runtime.generation(), proxy_runtime.url(), config.PROXY_MODE


def warm_available(endpoint):
    """已有可复用连接时，避免下一条 Smarty 再从故障 curl 路径起步。"""
    pool = getattr(_local, "pool", None)
    if pool is None or not pool.entries:
        return False
    try:
        signature = _signature()
    except httpx.ConnectError:
        # 这里只是优化提示，正式入口仍须先走 wait_ready/原有次数预算。
        return False
    entry = pool.entries.get((_origin(endpoint), signature, False))
    return bool(entry and time.monotonic() - entry["used"] <= 45
                and (not entry["tun"] or proxy_discovery.tun_active()))


def _check(signature, tun):
    if not proxy_runtime.wait_ready(timeout=0):
        raise TargetConnectError("任务已停止或网络未就绪，未发送 API 请求")
    if _signature() != signature or (tun and not proxy_discovery.tun_active()):
        raise TargetConnectError("网络路径已变化，未发送 API 请求")


@contextmanager
def connection(endpoint, *, timeout, direct=False):
    """每工人/同源复用。仅自动模式可退到已确认的活动 TUN，绝不裸直连回退；
    显式 direct=True 时始终直连（proxy=None, trust_env=False），不走系统代理。

    无凭证同源 HEAD 先完成握手；计费请求仍由调用方发送和计数。
    传输状态不明时销毁连接并原样抛出，不能包装成可重试建连错误。
    """
    direct = bool(direct)
    origin = _origin(endpoint)
    signature = _signature()
    pool = _pool()
    key = (origin, signature, direct)
    # 配置/网络换代后销毁旧连接；线程只服务有限几个 API 目标。
    for old in list(pool.entries):
        if old[1] != signature or (old[0] == origin and old[2] == direct and old != key):
            pool.entries.pop(old)["client"].close()
            pool.prefer_tun.discard(old)
    pool.prefer_tun = {old for old in pool.prefer_tun if old[1] == signature}
    entry = pool.entries.get(key)
    if entry and time.monotonic() - entry["used"] > 45:
        pool.entries.pop(key)["client"].close()
        entry = None
    if entry:
        try:
            _check(signature, entry["tun"])
        except Exception:
            pool.entries.pop(key)["client"].close()
            raise
    else:
        if direct:
            routes = [("", False)]
        else:
            proxy = signature[1]
            tun_fallback = bool(proxy and signature[2] == "auto" and proxy_discovery.tun_active())
            routes = [(proxy, False)]
            if tun_fallback:
                routes.append(("", True))
            if key in pool.prefer_tun and tun_fallback:
                routes.reverse()
        for index, (route, tun) in enumerate(routes):
            _check(signature, tun)
            client = httpx.Client(
                timeout=timeout, proxy=route or None, trust_env=False,
                follow_redirects=False,
                limits=httpx.Limits(max_connections=1, max_keepalive_connections=1,
                                   keepalive_expiry=60),
            )
            try:
                # 不传 API key、地址、请求参数、Referer；401/404 也已证明握手完成。
                # HEAD 不下载首页，避免慢流让“5 秒读取超时”反复续期。
                response = client.head(origin + "/", timeout=httpx.Timeout(5, connect=5))
                response.close()
                _check(signature, tun)
            except Exception as exc:
                client.close()
                warm_transport = isinstance(exc, (httpx.ReadTimeout, httpx.ReadError,
                    httpx.WriteTimeout, httpx.WriteError, httpx.RemoteProtocolError))
                safe = retryable_connect(exc) or warm_transport
                if index + 1 < len(routes) and safe:
                    continue
                if safe:
                    raise TargetConnectError("API 连接未建立，业务请求未发送") from None
                raise
            entry = {"client": client, "tun": tun, "used": time.monotonic()}
            pool.entries[key] = entry
            if tun:
                pool.prefer_tun.add(key)
            break
    try:
        yield entry["client"]
    except httpx.TransportError as exc:
        pool.entries.pop(key, None)
        entry["client"].close()
        if not direct and retryable_connect(exc) and signature[1] and signature[2] == "auto":
            pool.prefer_tun.add(key)
        if retryable_connect(exc):
            raise TargetConnectError("API 连接未建立，业务请求未发送") from None
        raise
    finally:
        entry["used"] = time.monotonic()
