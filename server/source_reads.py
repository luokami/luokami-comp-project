"""同一任务的网页调度。只缓存已成功解析的原始资料，不缓存业务判断或浏览器对象。"""
from collections import OrderedDict, deque
from contextlib import closing
from copy import deepcopy
import random
from threading import Lock
import time

from .shared_pacing import SharedPacing, VENDOR_OF
from .source_recovery import Cooling, _retry_after

# 限制开始频率。页面本身的加载耗时计入间隔，LoopNet 内部的慢速策略继续生效。
_GAPS = {"loopnet": 12.0, "cityfeet": 6.0, "crexi": 5.0, "commercialcafe": 5.0,
         "commercialsearch": 5.0, "officespace": 2.0, "cbre": 4.0}
# 同风控厂商最小起始间隔（CoStar=LoopNet+CityFeet，Yardi=CommercialCafe+CommercialSearch）。
_VENDOR_GAPS = {"costar": 5.0, "yardi": 4.5}
# 10 分钟滑动窗口软配额：(window_seconds, max_requests)。
_WINDOW_LIMITS = {
    "costar": (600.0, 30),
    "yardi": (600.0, 36),
    "crexi": (600.0, 36),
    "cbre": (600.0, 36),
    "officespace": (600.0, 60),
}


def detail_key(url):
    # 保留主机、路径大小写和查询参数；不能用楼栋归一地址合并不同挂牌。
    return ("detail", url.strip()) if url and url.strip() else None


class SourceReads:
    def __init__(self, pacing=None, *, clock=time.monotonic, gaps=None,
                 vendor_gaps=None, jitter=0.0, rng=random.random, window_limits=None):
        self._pacing = pacing or SharedPacing()
        self._clock = clock
        self._gaps = _GAPS if gaps is None else gaps
        self._vendor_gaps = _VENDOR_GAPS if vendor_gaps is None else vendor_gaps
        self._jitter = max(0.0, float(jitter))
        self._rng = rng
        self._window_limits = _WINDOW_LIMITS if window_limits is None else window_limits
        self._window_hits = {}
        self._factor = {}
        self._cache = OrderedDict()
        self._detail_due = {}
        self._active = set()
        self._busy_backoff = {}
        self._lock = Lock()

    def read_busy(self, source):
        # 同厂商的在途请求和内部限速等待期间，不让其他工人反复领取再放回。
        with self._lock:
            active = (VENDOR_OF.get(source) or source) in self._active
        return active or self._pacing.read_busy(source, vendor=VENDOR_OF.get(source))

    def _window_wait(self, bucket, now):
        spec = self._window_limits.get(bucket)
        if not spec:
            return 0.0
        window, limit = spec
        if limit <= 0 or window <= 0:
            return 0.0
        with self._lock:
            hits = self._window_hits.get(bucket)
            if not hits:
                return 0.0
            cutoff = now - window
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= limit:
                return max(0.05, hits[0] + window - now)
        return 0.0

    def _reserve_window(self, bucket, now):
        """检查与登记不可拆开；调用方同时持有站点/厂商许可。"""
        spec = self._window_limits.get(bucket)
        if not spec or spec[0] <= 0 or spec[1] <= 0:
            return 0.0
        window, limit = spec
        with self._lock:
            hits = self._window_hits.setdefault(bucket, deque())
            while hits and hits[0] <= now - window:
                hits.popleft()
            if len(hits) >= limit:
                return max(.05, hits[0] + window - now)
            hits.append(now)
            return 0.0

    def _get(self, key):
        with self._lock:
            entry = self._cache.get(key)
            if not entry:
                return None
            if entry[0] <= self._clock():
                del self._cache[key]
                return None
            self._cache.move_to_end(key)
        return deepcopy(entry[1])

    def _release_window(self, bucket, started):
        # 仍持有站点/厂商许可；只有计划失效且未发请求的本次预约可以撤销。
        with self._lock:
            hits = self._window_hits.get(bucket)
            if hits and hits[-1] == started:
                hits.pop()

    def _save(self, key, result):
        if (not result or result.get("status") == "fail" or result.get("blocked")
                or result.get("gone") or result.get("unverified_address")
                or result.get("requires_verification") or result.get("auth_required")
                or result.get("retryable") or result.get("identity_conflict")
                or (result.get("http_status") and result["http_status"] != 200)):
            return
        page = key[1][0] == "page"
        if page:
            if result.get("status") != "pass" or not result.get("candidates"):
                return
        elif key[1][0] == "profile":
            if not result.get("agent") or not (result.get("phone") or result.get("email")):
                return
        elif not result.get("address"):
            return
        entry = (self._clock() + (120 if page else 300), deepcopy(result))
        with self._lock:
            self._cache[key] = entry
            if len(self._cache) > 192:
                self._cache.popitem(last=False)

    def read(self, recovery, source, operation, cancelled, *, cache_key=None, optional=False,
             on_cooling=lambda pause: None, on_recovered=lambda: None, prepare_read=None,
             on_wait=lambda pause: None):
        """每次实际读取独占站点，等待和交还工人时无锁。只有网络请求可解除冷却。"""
        key = (source, cache_key) if cache_key else None
        detail = bool(cache_key and cache_key[0] == "detail" and not optional)
        yielded_priority = False
        reader = recovery.read(source, operation, cancelled, on_cooling=on_cooling,
                               on_recovered=on_recovered, stop_on_block=True, prepare_read=prepare_read,
                               on_wait=on_wait)
        with closing(reader):
            while not cancelled():
                if key and (hit := self._get(key)) is not None:
                    return hit
                if optional and not recovery.available(source):
                    return {"status": "fail", "blocked": True, "message": "来源冷却，保留缺失字段"}
                if (failure := recovery.failure(source)) is not None:
                    return failure
                wait = recovery.peek(source)
                if wait:
                    yield wait
                    continue
                if prepare_read is not None:
                    delay = prepare_read()
                    if delay > 0:
                        wait = Cooling(source, self._clock() + delay, "站点请求间隔", 0)
                        on_wait(wait)
                        yield wait
                        continue
                # 已派发的首条详情优先于下一次翻页或末页探测。最多让一次，避免列表饥饿。
                if not detail and not yielded_priority:
                    with self._lock:
                        due = self._detail_due.get(source, 0)
                    now = self._clock()
                    if due and due <= now + .05 and due + .45 > now:
                        yielded_priority = True
                        yield Cooling(source, due + .45, "优先读取已派发详情", 0)
                        continue
                vendor = VENDOR_OF.get(source)
                bucket = vendor or source
                now = self._clock()
                win_wait = self._window_wait(bucket, now)
                if win_wait > 0:
                    yield Cooling(source, now + win_wait, "窗口限流", 0)
                    continue
                jit = (1.0 + self._jitter * self._rng()) if self._jitter else 1.0
                gap = self._gaps.get(source, 1.0) * self._factor.get(source, 1.0) * jit
                vgap = self._vendor_gaps.get(vendor, 0.0) * jit if vendor else 0.0
                with self._pacing.try_acquire(source, gap, vendor=vendor, vendor_gap=vgap) as slot:
                    if not slot.acquired:
                        reason = ("共享冷却" if slot.cooling
                                  else "同厂商排队" if vendor else "同站请求排队")
                        delay = slot.wait
                        if slot.busy:
                            with self._lock:
                                backoff = self._busy_backoff.get(bucket, 0)
                                self._busy_backoff[bucket] = min(backoff + 1, 3)
                            delay = max(delay, min(5.0, 2.0 ** backoff))
                        wait = Cooling(source, self._clock() + delay, reason, 0)
                        if detail and not slot.cooling:
                            with self._lock:
                                self._detail_due[source] = wait.resume_at
                    else:
                        with self._lock:
                            self._busy_backoff.pop(bucket, None)
                        if detail:
                            with self._lock:
                                self._detail_due.pop(source, None)
                        if key and (hit := self._get(key)) is not None:
                            return hit
                        if optional and not recovery.available(source):
                            return {"status": "fail", "blocked": True}
                        # 锁外快检之后，其他工人可能已用完最后一个名额。
                        # 许可内重新检查并登记，失败后先释放许可再交还工人。
                        reservation_started = self._clock()
                        win_wait = self._reserve_window(bucket, reservation_started)
                        if win_wait:
                            wait = Cooling(source, self._clock() + win_wait, "窗口限流", 0)
                        else:
                            try:
                                with self._lock:
                                    self._active.add(bucket)
                                try:
                                    wait = next(reader)
                                finally:
                                    with self._lock:
                                        self._active.discard(bucket)
                            except StopIteration as done:
                                result = done.value
                                if result and (result.get("http_status") in (403, 429) or result.get("blocked")):
                                    slot.cooldown(max(180, _retry_after(result.get("retry_after"), time.time)))
                                elif result and result.get("status") != "fail":
                                    self._factor[source] = max(1.0, self._factor.get(source, 1.0) * .9)
                                    if key:
                                        self._save(key, result)
                                return result
                            if wait.attempt:
                                self._factor[source] = min(4.0, self._factor.get(source, 1.0) * 2)
                                slot.cooldown(max(0, wait.resume_at - self._clock()))
                            elif not wait.read_started:
                                self._release_window(bucket, reservation_started)
                yield wait
