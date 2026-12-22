"""流水线 Smarty 请求策略。仅重试明确未发送或被限流拒绝的请求。"""
from contextvars import ContextVar
from email.utils import parsedate_to_datetime
import math
import time

import httpx

from . import config, provider_http, proxy_runtime, store


# 每次核验的策略与当前工人隔离，旧版标准化工具不受影响。
current_policy = ContextVar("smarty_retry_policy", default=None)
_MAX_ATTEMPTS = 3
_MAX_WAIT = 15


def retry_after(response):
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    if raw.isascii() and raw.isdecimal():
        return int(raw) if len(raw) <= 10 else None
    try:
        when = parsedate_to_datetime(raw)
        if when.tzinfo is None:
            return None
        return max(0, math.ceil(when.timestamp() - time.time()))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


class _Policy:
    def __init__(self, stopped, emit):
        self.stopped, self.emit = stopped, emit
        self.attempts = 0
        self.kind = "unknown"
        self.history = []
        self.retry_after = 0

    def check_stop(self):
        if self.stopped():
            self.kind = "stopped"
            raise InterruptedError("Smarty 查询已停止")

    def _pause(self, delay):
        self.history.append({"kind": self.kind, "delay_s": delay})
        if self.emit:
            label = "接口限流" if self.kind == "rate_limit" else "连接失败，请求未发送"
            self.emit(f"Smarty {label}，{delay} 秒后重试（第 {self.attempts + 1}/{_MAX_ATTEMPTS} 次）", "warn")
        # 可在退避中及时响应终止，不打断已发送请求的结果处理。
        for _ in range(delay * 4):
            self.check_stop()
            time.sleep(0.25)

    def execute(self, request):
        while True:
            self.check_stop()
            if not proxy_runtime.wait_ready():
                self.check_stop()
                self.kind = "network"
                raise httpx.ConnectError("网络未就绪")
            self.check_stop()
            version = proxy_runtime.generation()
            # 退避期间别的工人可能已用完额度。
            if self.attempts and store.quota_today() >= config.SMARTY_DAILY_LIMIT:
                self.kind = "quota"
                raise InterruptedError("Smarty 当日额度已用完")
            self.attempts += 1
            # 进入传输阶段后默认不能重放。只允许下方明确列出的异常。
            self.kind = "uncertain_delivery"
            self.retry_after = 0
            try:
                result = request()
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError) as exc:
                safe = provider_http.retryable_connect(exc)
                self.kind = "network" if safe else "service"
                if self.attempts >= _MAX_ATTEMPTS or not safe:
                    raise
                self._pause(2 ** self.attempts)
                self.check_stop()
                # 目标专属暖连接失败不重置全局代理，避免所有工人陪等。
                if not isinstance(exc, provider_http.TargetConnectError):
                    proxy_runtime.recover(exc, version)
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code
                self.kind = {401: "auth", 402: "quota", 403: "auth", 429: "rate_limit"}.get(code, "service")
                if code != 429:
                    raise
                self.retry_after = retry_after(exc.response)
                if self.retry_after is None or self.attempts >= _MAX_ATTEMPTS or self.retry_after > _MAX_WAIT:
                    raise
                self._pause(max(self.retry_after, 2 ** self.attempts))
            except ValueError:
                self.kind = "service"
                raise
            else:
                self.kind = "service"
                return result

    def report(self, result):
        status = result["status"]
        kind = {"pass": "verified", "fail": "invalid", "quota": "quota"}.get(status, self.kind)
        if status == "fail" and "缺房间号" in result.get("message", ""):
            kind = "missing_suite"
        if self.kind == "unknown" and result.get("error_kind") == "auth":
            kind = "auth"
        if kind == "stopped":
            result["message"] = "Smarty 核验已停止，未发送后续请求"
        elif kind == "quota" and status != "quota":
            result.update(status="quota", message="Smarty 当日额度已用完，停止重试")
        elif kind == "uncertain_delivery":
            result["message"] += "，发送状态不明，未自动重放"
        result["smarty_retry"] = {
            "kind": kind, "attempts": self.attempts, "retries": max(0, self.attempts - 1),
            "retryable": kind == "network" or (kind == "rate_limit" and self.retry_after is not None),
            "retry_after_s": self.retry_after or 0, "history": self.history,
        }
        return result


def verify_address(address, tag="smarty", *, stopped=lambda: False, emit=None, verify=None):
    """保留旧核验返回格式，附加不含用户地址、URL 和密钥的重试记录。"""
    if verify is None:
        from .steps.smarty import verify_address as verify
    policy = _Policy(stopped, emit)
    if stopped():
        policy.kind = "stopped"
        return policy.report({"status": "suspect", "screenshot": "", "standard_address": ""})
    token = current_policy.set(policy)
    try:
        return policy.report(dict(verify(address, tag=tag)))
    finally:
        current_policy.reset(token)
