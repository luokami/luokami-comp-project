"""同一任务的网页调度。只缓存已成功解析的原始资料，不缓存业务判断或浏览器对象。"""
from collections import OrderedDict, deque
from contextlib import closing
from copy import deepcopy
import random
import re
from threading import Lock
import time

from .browser import NetworkRecoveryFailed
from .shared_pacing import SharedPacing, VENDOR_OF
from .source_recovery import Cooling, ReadDeferred, _retry_after

# 限制开始频率。页面本身的加载耗时计入间隔，LoopNet 内部的慢速策略继续生效。
_GAPS = {"loopnet": 15.0, "cityfeet": 7.5, "crexi": 6.25, "commercialcafe": 6.25,
         "commercialsearch": 6.25, "officespace": 2.5, "cbre": 5.0,
         "cimls": 5.0, "nai": 5.0}
# 同风控厂商最小起始间隔（CoStar=LoopNet+CityFeet，Yardi=CommercialCafe+CommercialSearch）。
_VENDOR_GAPS = {"costar": 6.25, "yardi": 5.625}
NETWORK_PAUSE_SECONDS = 60
# 10 分钟滑动窗口软配额：(window_seconds, max_requests)。
_WINDOW_LIMITS = {
    "costar": (600.0, 30),
    "yardi": (600.0, 36),
    "crexi": (600.0, 36),
    "cbre": (600.0, 36),
    "officespace": (600.0, 60),
    "cimls": (600.0, 36),
    "nai": (600.0, 36),
}


def detail_key(url, revision=None):
    # 保留主机、路径大小写和查询参数；不能用楼栋归一地址合并不同挂牌。
    if not url or not url.strip():
        return None
    return ("detail", url.strip(), revision) if revision else ("detail", url.strip())


class SourceReads:
    def __init__(self, pacing=None, *, clock=time.monotonic, gaps=None,
                 vendor_gaps=None, jitter=0.0, rng=random.random, window_limits=None,
                 persistent_cache=None, observer=None):
        self._pacing = pacing or SharedPacing()
        self._persistent_cache = persistent_cache
        self._observer = observer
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

    def observe_cards(self, source, cards):
        """挂牌变化立即清理内存旧版，避免价格改回原值时复用旧详情。"""
        revisions = {c["listing_url"].strip(): c["_revision"] for c in cards
                     if c.get("_revision") and c.get("listing_url")}
        with self._lock:
            for key in list(self._cache):
                name, item = key
                if (name == source and item[0] == "detail" and item[1] in revisions
                        and item != detail_key(item[1], revisions[item[1]])):
                    del self._cache[key]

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
                or result.get("cancelled") or result.get("not_found") or result.get("spaces_incomplete")
                or (result.get("http_status") and result["http_status"] != 200)):
            return
        page = key[1][0] == "page"
        if page:
            if result.get("status") != "pass" or not result.get("candidates"):
                return
            if result.get("skipped_count") or any(c.get("_loopnet_card") or c.get("_screen_card") or c.get("_listing_card_photo") for c in result["candidates"]
                                                   if isinstance(c, dict)):
                return  # 缺地址页需要重新读取；列表图只在派发队列中短暂保存。
        elif key[1][0] == "profile":
            if not result.get("agent") or not (result.get("phone") or result.get("email")):
                return
        elif not result.get("address"):
            return
        if key[1][0] == "detail":
            if "photo_urls" in result and not result["photo_urls"]:
                return  # 不把一次图库缺失带入后续补抓。
            if self._persistent_cache is not None:
                try:
                    self._persistent_cache.save(key[0], key[1][1], result, *key[1][2:])
                except Exception:
                    pass  # 外部缓存故障不能丢掉已经取得的原始详情。
        try:
            entry = (self._clock() + (120 if page else 300), deepcopy(result))
        except Exception:
            return  # 非拷贝型浏览器对象等不能进入缓存。
        with self._lock:
            self._cache[key] = entry
            if len(self._cache) > 192:
                self._cache.popitem(last=False)

    def _observe(self, source, cache_key, result, duration_ms, from_cache):
        if self._observer:
            try:
                self._observer(source, cache_key, result, duration_ms, from_cache)
            except Exception:
                pass  # 日志不可用时继续处理原结果。

    def _observed_read(self, source, cache_key, operation):
        started = self._clock()
        try:
            result = operation()
        except Exception as exc:
            if not isinstance(exc, ReadDeferred) or exc.started:
                error = {"status": "fail", "error_type": type(exc).__name__}
                if isinstance(exc, NetworkRecoveryFailed):
                    error.update(error_type="NetworkError", network_code=exc.network_code)
                elif code := re.search(r"net::(ERR_[A-Z_]+)\b", str(exc)):
                    error["network_code"] = code[1]
                self._observe(source, cache_key, error, round((self._clock() - started) * 1000), False)
            raise
        self._observe(source, cache_key, result, round((self._clock() - started) * 1000), False)
        return result

    def read(self, recovery, source, operation, cancelled, *, cache_key=None, optional=False,
             on_cooling=lambda pause: None, on_recovered=lambda: None, prepare_read=None,
             on_wait=lambda pause: None):
        """每次实际读取独占站点，等待和交还工人时无锁。只有网络请求可解除冷却。"""
        key = (source, cache_key) if cache_key else None
        detail = bool(cache_key and cache_key[0] == "detail" and not optional)
        yielded_priority = False
        fetch = (lambda: self._observed_read(source, cache_key, operation)) if self._observer else operation
        reader = recovery.read(source, fetch, cancelled, on_cooling=on_cooling,
                               on_recovered=on_recovered, stop_on_block=True, prepare_read=prepare_read,
                               on_wait=on_wait)
        # 磁盘每个读取计划只查一次，等待轮询不重复计算未命中。读取后不续期。
        check_disk = self._persistent_cache is not None and key and cache_key[0] == "detail"
        with closing(reader):
            while not cancelled():
                hit = self._get(key) if key else None
                if hit is None and check_disk:
                    check_disk = False
                    try:
                        hit = self._persistent_cache.get(source, *cache_key[1:])
                    except Exception:
                        pass  # 仅把持久层故障当未命中，保留实际读取的异常。
                if hit is not None:
                    self._observe(source, cache_key, hit, 0, True)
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
                vendor = VENDOR_OF.get(source)
                bucket = vendor or source
                now = self._clock()
                win_wait = self._window_wait(bucket, now)
                if win_wait > 0:
                    wait = Cooling(source, now + win_wait, "窗口限流", 0)
                    if detail:
                        with self._lock:
                            self._detail_due[bucket] = wait.resume_at
                    on_wait(wait)
                    yield wait
                    continue
                # 已派发的首条详情优先于下一次翻页或末页探测。最多让一次，避免列表饥饿。
                if not detail and not yielded_priority:
                    with self._lock:
                        due = self._detail_due.get(bucket, 0)
                    now = self._clock()
                    if due and due <= now + .05 and due + .45 > now:
                        yielded_priority = True
                        yield Cooling(source, due + .45, "优先读取已派发详情", 0)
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
                                self._detail_due[bucket] = wait.resume_at
                    else:
                        with self._lock:
                            self._busy_backoff.pop(bucket, None)
                        if detail:
                            with self._lock:
                                self._detail_due.pop(bucket, None)
                        if key and (hit := self._get(key)) is not None:
                            self._observe(source, cache_key, hit, 0, True)
                            return hit
                        if optional and not recovery.available(source):
                            return {"status": "fail", "blocked": True}
                        # 锁外快检之后，其他工人可能已用完最后一个名额。
                        # 许可内重新检查并登记，失败后先释放许可再交还工人。
                        reservation_started = self._clock()
                        win_wait = self._reserve_window(bucket, reservation_started)
                        if win_wait:
                            wait = Cooling(source, self._clock() + win_wait, "窗口限流", 0)
                            if detail:
                                with self._lock:
                                    self._detail_due[bucket] = wait.resume_at
                        else:
                            try:
                                with self._lock:
                                    self._active.add(bucket)
                                try:
                                    wait = next(reader)
                                finally:
                                    with self._lock:
                                        self._active.discard(bucket)
                            except NetworkRecoveryFailed:
                                # 只暂停产生连接错误的站点，不消耗 HTTP 拒绝重试次数。
                                if not cancelled():
                                    slot.cooldown(NETWORK_PAUSE_SECONDS)
                                raise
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
                if not wait.attempt:
                    on_wait(wait)
                yield wait
