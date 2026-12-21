"""同一任务的网页调度。只缓存已成功解析的原始资料，不缓存业务判断或浏览器对象。"""
from collections import OrderedDict
from contextlib import closing
from copy import deepcopy
from threading import Lock
import time

from .shared_pacing import SharedPacing
from .source_recovery import Cooling, _retry_after

# 限制开始频率。页面本身的加载耗时计入间隔，LoopNet 内部的慢速策略继续生效。
_GAPS = {"loopnet": 12.0, "cityfeet": 3.0, "crexi": 2.0, "commercialcafe": 2.5,
         "commercialsearch": 2.5, "officespace": 1.0, "cbre": 2.0}


def detail_key(url):
    # 保留主机、路径大小写和查询参数；不能用楼栋归一地址合并不同挂牌。
    return ("detail", url.strip()) if url and url.strip() else None


class SourceReads:
    def __init__(self, pacing=None, *, clock=time.monotonic, gaps=None):
        self._pacing = pacing or SharedPacing()
        self._clock = clock
        self._gaps = _GAPS if gaps is None else gaps
        self._factor = {}
        self._cache = OrderedDict()
        self._detail_due = {}
        self._lock = Lock()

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
             on_cooling=lambda pause: None, on_recovered=lambda: None):
        """每次实际读取独占站点，等待和交还工人时无锁。只有网络请求可解除冷却。"""
        key = (source, cache_key) if cache_key else None
        detail = bool(cache_key and cache_key[0] == "detail" and not optional)
        yielded_priority = False
        reader = recovery.read(source, operation, cancelled, on_cooling=on_cooling,
                               on_recovered=on_recovered, stop_on_block=True)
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
                # 已派发的首条详情优先于下一次翻页或末页探测。最多让一次，避免列表饥饿。
                if not detail and not yielded_priority:
                    with self._lock:
                        due = self._detail_due.get(source, 0)
                    now = self._clock()
                    if due and due <= now + .05 and due + .45 > now:
                        yielded_priority = True
                        yield Cooling(source, due + .45, "优先读取已派发详情", 0)
                        continue
                gap = self._gaps.get(source, 1.0) * self._factor.get(source, 1.0)
                with self._pacing.try_acquire(source, gap) as slot:
                    if not slot.acquired:
                        wait = Cooling(source, self._clock() + slot.wait,
                                       "共享冷却" if slot.cooling else "同站请求排队", 0)
                        if detail and not slot.cooling:
                            with self._lock:
                                self._detail_due[source] = wait.resume_at
                    else:
                        if detail:
                            with self._lock:
                                self._detail_due.pop(source, None)
                        if key and (hit := self._get(key)) is not None:
                            return hit
                        if optional and not recovery.available(source):
                            return {"status": "fail", "blocked": True}
                        try:
                            wait = next(reader)
                        except StopIteration as done:
                            result = done.value
                            if result and (result.get("http_status") in (403, 429) or result.get("blocked")):
                                slot.cooldown(max(180, _retry_after(result.get("retry_after"), time.time)))
                            elif result and result.get("status") != "fail":
                                self._factor[source] = max(1.0, self._factor.get(source, 1.0) * .9)
                                if key:
                                    self._save(key, result)
                            return result
                        self._factor[source] = min(4.0, self._factor.get(source, 1.0) * 2)
                        slot.cooldown(max(0, wait.resume_at - self._clock()))
                yield wait
