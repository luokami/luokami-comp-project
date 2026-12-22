"""采集诊断。只保存白名单字段，日志故障不能改变采集结果。"""
import hashlib
import json
import re
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import config

_context = ContextVar("request_log", default=("", "", None, None))
_lock = threading.Lock()
_MAX_BYTES = 5 * 1024 * 1024
_COUNTS = ("extracted_count", "request_count", "saved_count", "valid_count", "candidate_count",
           "unique_count", "image_index", "page")
_SOURCES = {"crexi", "cbre", "commercialcafe", "commercialsearch", "loopnet", "cityfeet", "officespace"}


@contextmanager
def context(task_id="", source="", record_id=None, observer=None):
    """在工人线程内关联本次图片请求，退出作用域后不会串到下一条记录。"""
    token = _context.set((task_id, source, record_id, observer))
    try:
        yield
    finally:
        _context.reset(token)


def sanitized_url(url):
    """保留站点和路径指纹用于关联重复请求，原始路径也可能包含口令或签名。"""
    try:
        parsed = urlsplit(url or "")
        host = parsed.hostname or ""
        if parsed.scheme not in ("http", "https") or not re.fullmatch(r"[a-z0-9.-]+", host):
            return ""
        path_id = hashlib.sha256(parsed.path.encode()).hexdigest()[:16]
        return f"{parsed.scheme}://{host}/{path_id}"
    except (ValueError, TypeError, AttributeError, UnicodeError):
        return ""


def source_of(url):
    try:
        host = (urlsplit(url or "").hostname or "").removeprefix("www.")
        name = host.removesuffix(".com")
        return name if host.endswith(".com") and name in _SOURCES else ""
    except (ValueError, TypeError, AttributeError):
        return ""


def classify_error(*, status=None, exception=None, result=None):
    """HTTP 响应与 CONNECT 失败分开。禁止依据 URL 中出现的数字推断状态码。"""
    info = result if isinstance(result, dict) else {}
    status = status if status is not None else info.get("http_status")
    if type(status) is int and status >= 400:
        return {401: "auth401", 403: "forbidden403", 404: "not_found404",
                407: "proxy_auth407", 410: "gone410", 429: "rate_limited429"}.get(
                    status, "server5xx" if 500 <= status < 600 else "http_error")
    if info.get("cancelled"):
        return "cancelled"
    if info.get("auth_required"):
        return "auth_required"
    if info.get("requires_verification"):
        return "verification_required"
    name = (type(exception).__name__ if exception is not None else _label(info.get("error_type"))).lower()
    text = str(exception if exception is not None else info.get("message", ""))[:2000].lower()
    # SourceReads 只传异常类名与受限网络码；二者仅参与分类，不持久化。
    code = info.get("network_code")
    if isinstance(code, str) and re.fullmatch(r"(?:net::)?ERR_[A-Z0-9_]{1,64}", code):
        text += " net::" + code.removeprefix("net::").lower()
    if "proxy authentication required" in text or "err_proxy_auth" in text or re.search(
            r"\b(?:connect|http(?:/\d\.\d)?)\s+407\b", text) or (
            name == "proxyerror" and re.match(r"407\b", text)):
        return "proxy_auth407"
    if re.search(r"\bconnect(?:\s+response)?\s*[:=]?\s*403\b", text) or (
            name == "proxyerror" and re.match(r"(?:http\s+)?403\b", text)):
        return "proxy_connect_403"
    if any(s in text for s in ("err_tunnel_connection_failed", "err_proxy_connection_failed",
                               "err_no_supported_proxies", "err_socks_connection_failed")):
        return "proxy_connection"
    if name in ("gaierror", "dnserror", "dns") or any(s in text for s in (
            "name_not_resolved", "getaddrinfo failed", "name or service not known", "eai_again",
            "temporary failure in name resolution", "enotfound", "err_dns_")):
        return "dns"
    if "ssl" in name or "tls" in name or any(s in text for s in (
            "ssl:", "ssl_", "tls handshake", "certificate_verify_failed", "err_cert_", "err_ssl_")):
        return "tls"
    if "timeout" in name or any(s in text for s in ("timed out", "timed_out", "timeout", "超时")):
        return "timeout"
    if name == "proxyerror":
        return "proxy_connection"
    if exception is not None or "net::err_" in text or name in (
            "connecterror", "connectionerror", "connectionreseterror", "connectionrefusederror",
            "transporterror", "networkerror", "readerror", "writeerror", "remoteprotocolerror"):
        return "transport"
    if info.get("blocked"):
        return "blocked"
    if info.get("not_found") or info.get("gone"):
        return "not_found"
    if info.get("unverified_address"):
        return "unverified_address"
    return "source_error" if info.get("status") == "fail" else ""


def _write(event):
    # 测试或隔离库不应污染正在运行的采集日志。
    root = Path(config.DATA_DIR)
    if str(config.DB_PATH) == ":memory:" or Path(config.DB_PATH).parent != root:
        return
    path = root / "request_events.jsonl"
    line = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    with _lock:
        if path.exists() and path.stat().st_size + len(line) > _MAX_BYTES:
            previous = path.with_suffix(".jsonl.1")
            if previous.exists():
                previous.replace(path.with_suffix(".jsonl.2"))
            path.replace(previous)
        with path.open("ab") as stream:
            stream.write(line)


def _label(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value) else ""


def record_event(*, stage, source="", task_id="", record_id=None, url="", http_status=None,
                 duration_ms=0, bytes=None, outcome="", error_kind="", retryable=False, attempt=1,
                 result=None, exception=None, **counts):
    """观测器与磁盘各自隔离，均只接收脱敏后的事件。"""
    try:
        task, site, rid, observer = _context.get()
        info = result if isinstance(result, dict) else {}
        status = http_status if http_status is not None else info.get("http_status")
        kind = error_kind or classify_error(status=status, exception=exception, result=info)
        record_id = record_id if record_id is not None else rid
        event = dict(ts=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                     stage=_label(stage), source=_label(source or site or source_of(url)),
                     task_id=_label(task_id or task), record_id=record_id if type(record_id) is int else None,
                     sanitized_url=sanitized_url(url), http_status=status if type(status) is int else None,
                     duration_ms=max(0, int(duration_ms)), bytes=bytes if type(bytes) is int else None,
                     outcome=_label(outcome or ("failure" if kind else "success")),
                     error_kind=_label(kind), retryable=bool(retryable or info.get("retryable")),
                     attempt=max(0, int(attempt)))
        for name in _COUNTS:
            if type(counts.get(name)) is int:
                event[name] = counts[name]
        for name in ("cancelled", "auth_required", "requires_verification", "cache_hit", "from_cache"):
            if name in counts or name in info:
                event[name] = bool(counts.get(name, info.get(name)))
    except Exception:
        return {}
    try:
        _write(event)
    except Exception:
        pass
    if observer is not None:
        try:
            observer(event.copy())
        except Exception:
            pass
    return event
