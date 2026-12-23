"""任务级的站点冷却。读者把等待交给调度器，持锁时不访问网络或调用回调。"""
import time
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from threading import Lock


class ReadDeferred(RuntimeError):
    """尚未开始网络读取，将站点内部等待交还调度器。"""
    def __init__(self, delay):
        self.delay = max(0.2, float(delay))
        self.started = False
        super().__init__("站点请求间隔未到期")


@dataclass(frozen=True)
class Cooling:
    source: str
    resume_at: float
    reason: str
    attempt: int
    read_started: bool = False


@dataclass
class _State:
    attempts: int = 0
    pause: Cooling | None = None
    probing: bool = False
    denied: dict | None = None
    exhausted: bool = False
    resume_city_after: float | None = None
    check_at: float | None = None
    checked: bool = False


def _retry_after(raw, wall_clock):
    if isinstance(raw, int):
        return max(raw, 0)
    value = str(raw or "").strip()
    if value.isascii() and value.isdecimal():
        # 超长数值也不能截断后提前重试。
        return float(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, date.timestamp() - wall_clock())
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def _manual(info):
    return info.get("auth_required") or info.get("requires_verification") or info.get("http_status") == 401


def _recovered(info):
    if not info or _manual(info) or info.get("blocked"):
        return False
    code = info.get("http_status")
    # 单个挂牌已确认失效，站点已能正常应答，其他挂牌可以继续。
    if info.get("status") == "fail":
        return code in (404, 410) and bool(info.get("gone") or info.get("not_found"))
    if isinstance(code, int):
        return 200 <= code < 300 or code in (404, 410)
    return bool(info.get("status") in ("pass", "warn") or info.get("address")
                or info.get("gone") or info.get("not_found") or info.get("empty"))


def _failure(info):
    # 详情和列表共用同一状态，详情拒绝时也应给列表调用方完整的失败结构。
    code = info.get("http_status")
    reason = f"HTTP {code}" if isinstance(code, int) else "访问受限"
    return {"message": reason, "screenshot": "", "total_pages": 0, **info,
            "status": "fail", "blocked": True, "candidates": [],
            "retryable": False, "recovery_exhausted": True}


class SourceRecovery:
    def __init__(self, clock=time.monotonic, wall_clock=time.time, delays=(60, 180), max_delay=900,
                 *, scheduler=None, background=False):
        self._scheduler = scheduler
        self._clock = clock
        self._wall_clock = wall_clock
        self._delays = tuple(delays)
        self._max_delay = max_delay
        self._lock = Lock()
        self._states = {}
        self.background = background

    def _defer(self, state, info):
        """仅普通限流可自动检测。认证、挑战和不明拦截保持暂停。"""
        if not self.background or not state.exhausted:
            return
        denied = state.denied or {}
        if _manual(info) or _manual(denied) or denied.get("http_status") not in (403, 429):
            state.check_at = None
            return
        delay = max(3600 if state.checked else 1800, _retry_after(info.get("retry_after"), self._wall_clock))
        state.check_at = max(state.check_at or 0, self._clock() + delay)

    def check_at(self, source):
        with self._lock:
            state = self._states.get(source)
            return state.check_at if state and state.exhausted else None

    def snapshot(self):
        """只向同一排班的下一班传递状态，不保存网址、图片或原始错误。"""
        with self._lock:
            return {key: _State(attempts=s.attempts, pause=s.pause, exhausted=s.exhausted,
                                checked=s.checked, check_at=s.check_at,
                                denied={k: s.denied[k] for k in ("http_status", "auth_required",
                                        "requires_verification", "blocked") if k in s.denied})
                    for key, s in self._states.items() if s.denied and (s.exhausted or s.pause)}

    def restore(self, saved):
        with self._lock:
            self._states.update(saved)

    def hold_manual(self, source):
        with self._lock:
            self._states[source] = _State(exhausted=True, denied={
                "blocked": True, "requires_verification": True})

    def background_probe(self, source, operation, cancelled, **callbacks):
        """受限状态下仅列表线程试读一次。全程复用站点、厂商和窗口配额。"""
        with self._lock:
            state = self._states.get(source)
            if (not state or not state.exhausted or state.probing or state.check_at is None
                    or self._clock() < state.check_at):
                return None
            state.probing = True
        # 原策略继续阻止其他工人，独立探测不读缓存、不重复短重试。
        policy = SourceRecovery(clock=self._clock, wall_clock=self._wall_clock,
                                scheduler=self._scheduler, delays=())
        info = {}
        started = False
        def once():
            nonlocal started
            started = True
            try:
                return operation()
            except ReadDeferred as exc:
                started = exc.started
                raise
        try:
            info = (yield from policy.scheduled(source, once, cancelled, **callbacks)) or {}
        except Exception:
            info = {"status": "fail"}
        finally:
            with self._lock:
                state.probing = False
                if started and state.check_at is not None:
                    state.checked = True
                    if (_recovered(info) and not info.get("retryable") and info.get("page_ok") is not False
                            and not info.get("bad_city") and not info.get("parse_failed")
                            and (info.get("candidates") or info.get("empty") or info.get("filtered"))):
                        del self._states[source]
                    else:
                        if _manual(info) or info.get("http_status") in (403, 429):
                            state.denied = info
                        elif info.get("blocked"):
                            state.denied = {"blocked": True}
                        self._defer(state, info)
        return info

    def scheduled(self, source, operation, cancelled, *, cache_key=None, optional=False, **callbacks):
        if self._scheduler is None:
            return self.read(source, operation, cancelled, **callbacks)
        return self._scheduler.read(self, source, operation, cancelled, cache_key=cache_key,
                                    optional=optional, **callbacks)

    def _waiting(self, state):
        if state.exhausted or not state.pause:
            return None
        now = self._clock()
        if state.probing:
            pause = state.pause
            return Cooling(pause.source, max(now + 0.25, pause.resume_at), pause.reason, pause.attempt)
        return state.pause if now < state.pause.resume_at else None

    def peek(self, source):
        with self._lock:
            state = self._states.get(source)
            return self._waiting(state) if state else None

    def available(self, source):
        """可选跨源请求不承担恢复探测，必须等主流程确认恢复。"""
        with self._lock:
            state = self._states.get(source)
            return state is None or (state.pause is None and not state.exhausted)

    def read_busy(self, source):
        return self._scheduler is not None and self._scheduler.read_busy(source)

    def failure(self, source):
        with self._lock:
            state = self._states.get(source)
            return _failure(state.denied) if state and state.exhausted else None

    def _schedule(self, source, state, earliest):
        now = self._clock()
        if state.attempts >= len(self._delays):
            state.exhausted = True
            return
        resume = max(earliest, now + self._delays[state.attempts])
        if resume > now + self._max_delay:
            state.exhausted = True
            return
        state.attempts += 1
        state.pause = Cooling(source, resume, f"HTTP {state.denied['http_status']}", state.attempts)

    def _deny(self, source, state, info, probe):
        state.denied = info.copy()
        minimum = _retry_after(info.get("retry_after"), self._wall_clock)
        if minimum > self._max_delay:
            state.exhausted = True
            return
        earliest = self._clock() + minimum
        if state.pause and not probe:
            # 同一波已在途请求只消耗一次预算，较晚的 Retry-After 仍然有效。
            old = state.pause
            if minimum and earliest > old.resume_at:
                state.pause = Cooling(source, earliest, old.reason, old.attempt)
        else:
            self._schedule(source, state, max(earliest, state.pause.resume_at) if probe else earliest)
        if source == "commercialcafe" and state.exhausted and not _manual(info):
            # 普通拒绝用尽当轮预算后仅允许在后续城市试读。过长 Retry-After、登录和人机验证不在此列。
            state.resume_city_after = max(earliest, self._clock() + 1800)

    def resume_for_city(self, source):
        if self.background:
            return False
        with self._lock:
            state = self._states.get(source)
            if (state and state.exhausted and state.resume_city_after is not None
                    and self._clock() >= state.resume_city_after and not _manual(state.denied or {})):
                del self._states[source]
                return True
            return False

    def read(self, source, operation, cancelled=lambda: False, on_cooling=lambda pause: None,
             on_recovered=lambda: None, *, stop_on_block=False, prepare_read=None,
             on_wait=lambda pause: None):
        """yield 冷却信号，恢复后重做本读者的操作。整个任务内不重置已用次数。"""
        notified = 0
        while not cancelled():
            with self._lock:
                state = self._states.setdefault(source, _State())
                if state.exhausted:
                    return _failure(state.denied)
                wait = self._waiting(state)
                probe = state.pause if not wait else None
                if probe:
                    state.probing = True
            if wait:
                if wait.attempt != notified:
                    notified = wait.attempt
                    on_cooling(wait)
                yield wait
                continue

            try:
                if prepare_read is not None:
                    delay = prepare_read()
                    if delay > 0:
                        raise ReadDeferred(delay)
                result = operation()
                if result is not None and not isinstance(result, dict):
                    raise TypeError("来源读取结果必须为 dict 或 None")
                info = result or {}
                code = info.get("http_status")
                retry = isinstance(code, int) and code in (403, 429) and not _manual(info)
            except ReadDeferred as pending:
                if probe:
                    with self._lock:
                        state.probing = False
                wait = Cooling(source, self._clock() + pending.delay, "站点请求间隔", 0,
                               read_started=pending.started)
                on_wait(wait)
                yield wait
                continue
            except BaseException:
                if probe:
                    with self._lock:
                        state.probing = False
                        state.exhausted = True
                        self._defer(state, {})
                raise

            restored = False
            with self._lock:
                if probe:
                    state.probing = False
                if retry and not state.exhausted:
                    self._deny(source, state, info, probe)
                elif not state.exhausted and (_manual(info) or
                                              ((state.pause or stop_on_block) and info.get("blocked"))):
                    state.denied = info.copy()
                    state.exhausted = True
                elif probe and not state.exhausted:
                    # 只有本轮唯一探测者能确认已恢复，旧请求迟到的成功不能解除冷却。
                    if not _recovered(info):
                        state.exhausted = True
                    elif state.pause.resume_at > self._clock():
                        # 探测发出后，另一在途请求才返回了更长的 Retry-After。
                        self._schedule(source, state, state.pause.resume_at)
                    else:
                        state.pause = state.denied = None
                        restored = True
                if state.exhausted:
                    self._defer(state, info)
                if state.exhausted and (retry or info.get("blocked") or _manual(info) or result is None):
                    return _failure(state.denied)
            if restored:
                on_recovered()
            if not retry:
                return result
