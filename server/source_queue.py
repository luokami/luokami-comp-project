"""领取候选时略过正在冷却的来源，保留原候选且不消耗业务记录。"""
import math
import queue
import time
from collections import Counter, deque
from itertools import chain

from .shared_pacing import VENDOR_OF
from .feed_sites import LABELS


_NAMES = LABELS
_VERIFY_BURST = 3


class SourceQueue:
    def __init__(self, recovery, default_source, maxsize=60, *, queue_factory=queue.Queue, track=False):
        self._ready = queue_factory(maxsize=maxsize)
        self._recovery = recovery
        self._default_source = default_source
        self._deferred = deque()
        self._inflight = Counter()
        self._downstream = {}
        self._track = track
        self._read_after = {}
        self._turn = 0
        self._last_pick = {}
        self._verified_streak = 0

    def defer(self, candidate, *, read_after=0):
        with self._ready.not_empty:
            if read_after:
                source = self._source(candidate)
                self._read_after[source] = max(self._read_after.get(source, 0), read_after)
            self._deferred.append(candidate)
            self._ready.not_empty.notify()

    def _source(self, item):
        return (item.get("source") or self._default_source).strip().lower()

    @staticmethod
    def _can_verify(item):
        return bool(item.get("_verification_ready") or item.get("_cache_hint") or item.get("detail_loaded")
                    or getattr(item.get("_queued"), "resume", False)
                    or ("_preloaded_detail" in item and (item.get("address") or item.get("listing_url"))))

    def _reason(self, source, item, local, states, deadlines=None):
        gate = item.get("_round_ready")
        if (local or item.get("_awaiting_round")) and gate is not None and not gate.is_set():
            return "等合并"
        # 未预读的候选可在跨源核对期间先读取详情，已读完的无需重新占用站点。
        if local or "_preloaded_detail" in item:
            return ""
        if source not in states:
            # 已停止读取的来源交给工人走受限收尾分支，旧的详情间隔不应继续占队列。
            failure = getattr(self._recovery, "failure", None)
            if callable(failure) and isinstance(failure(source), dict):
                states[source] = "停止读取"
                return ""
            pause = self._recovery.peek(source)
            if pause is not None:
                states[source] = "冷却"
                if deadlines is not None:
                    deadlines[source] = getattr(pause, "resume_at", None)
            elif self._recovery.read_busy(source):
                states[source] = "同站或同厂商忙" if source in VENDOR_OF else "同站忙"
            else:
                states[source] = ""
        if states[source] == "停止读取":
            return ""
        if states[source]:
            return states[source]
        if item.get("listing_url") and self._read_after.get(source, 0) > time.monotonic():
            return "冷却"
        return ""

    def source_depth(self, source):
        source = source.strip().lower()
        with self._ready.mutex:
            return sum(1 for item in chain(self._deferred, self._ready.queue)
                       if item is not None and self._source(item) == source)

    def outstanding(self, source):
        """翻页要算上已领走但尚未处理完的候选，防止工人刚取走就补满。"""
        with self._ready.mutex:
            return self._inflight[source] + sum(
                1 for item in chain(self._deferred, self._ready.queue)
                if item is not None and self._source(item) == source)

    def detail_finished(self, item):
        """图片和核查仍属在途任务，但不再占用下一批详情的补货名额。"""
        if self._track:
            with self._ready.mutex:
                self._downstream[id(item)] = self._source(item)

    def pending_reads(self, source):
        with self._ready.mutex:
            active = self._inflight[source] - sum(k == source for k in self._downstream.values())
            return max(0, active) + sum(
                item is not None and self._source(item) == source and not self._can_verify(item)
                for item in chain(self._deferred, self._ready.queue))

    def claims(self, cancelled, producer_done):
        while not cancelled():
            try:
                item = self.get(timeout=2)
            except queue.Empty:
                if producer_done.is_set() and self.empty():
                    return
                continue
            if item is None:
                return
            source = self._source(item)
            try:
                yield item
            finally:
                if self._track:
                    with self._ready.mutex:
                        self._downstream.pop(id(item), None)
                        self._inflight[source] -= 1

    def available_slots(self):
        """可立即核查的条数，加上可并行预读的独立站点数。"""
        local_count, lanes, states = 0, set(), {}
        with self._ready.mutex:
            for item in chain(self._deferred, self._ready.queue):
                if item is None:
                    continue
                source = self._source(item)
                local = self._can_verify(item)
                if self._reason(source, item, local, states):
                    continue
                if local:
                    local_count += 1
                elif not self._recovery.failure(source):
                    lanes.add(VENDOR_OF.get(source, source))
        return local_count + len(lanes)

    def only_cooling(self):
        """有挂起候选，且没有工人在处理、没有可领或等待合并的候选。"""
        states = {}
        with self._ready.mutex:
            if any(self._inflight.values()) or not (self._deferred or self._ready.queue):
                return False
            return all(item is not None and self._reason(
                self._source(item), item, self._can_verify(item), states) == "冷却"
                for item in chain(self._deferred, self._ready.queue))

    def park_cooling(self, required_sources, alternatives, *, minimum=8):
        """调度器已交付整批后，原子移交仅剩的长冷却候选。保留绝对期限。"""
        with self._ready.not_full:
            if any(self._inflight.values()):
                return []
            items = [*self._deferred, *self._ready.queue]
            if not items or any(item is None for item in items):
                return []
            keys = {self._source(item) for item in items}
            if required_sources - keys or not alternatives - keys:
                return []
            states, deadlines = {}, {}
            cutoff = time.monotonic() + minimum
            parked = []
            for item in items:
                key = self._source(item)
                if self._reason(key, item, self._can_verify(item), states, deadlines) != "冷却":
                    return []
                # 来源拒绝的时间由任务级 recovery 管理；只移交本地详情间隔。
                after = self._read_after.get(key, 0) if item.get("listing_url") else 0
                if max(after, deadlines.get(key) or 0) <= cutoff:
                    return []
                parked.append((item, after))
            self._deferred.clear()
            self._ready.queue.clear()
            self._ready.not_full.notify_all()
            return parked

    def cooldown_status(self):
        """只展示被冷却挡住的候选。站点暂停和详情间隔均到期后才能再次领取。"""
        states, deadlines, counts = {}, {}, Counter()
        with self._ready.mutex:
            for item in chain(self._deferred, self._ready.queue):
                if item is None:
                    continue
                source = self._source(item)
                if self._reason(source, item, self._can_verify(item), states, deadlines) != "冷却":
                    continue
                counts[source] += 1
                if item.get("listing_url") and deadlines.get(source, 0) is not None:
                    deadlines[source] = max(deadlines.get(source, 0), self._read_after.get(source, 0))
        now = time.monotonic()
        result = []
        for source, count in counts.items():
            until = deadlines.get(source)
            seconds = max(0, math.ceil(until - now)) if until is not None and math.isfinite(until) else None
            result.append(dict(source=source, label=_NAMES.get(source, "其他"), count=count, seconds=seconds))
        return result

    def wait_summary(self):
        """只读快照。不要把候选地址、外部异常和链接写入工人提示。"""
        groups, states = {}, {}
        with self._ready.mutex:
            for item in chain(self._deferred, self._ready.queue):
                if item is None:
                    continue
                source = self._source(item)
                reason = self._reason(source, item, self._can_verify(item), states) or "可领取"
                groups.setdefault(reason, Counter())[_NAMES.get(source, "其他")] += 1
        if not groups:
            return "候选队列为空，等待列表返回"
        parts = []
        for reason, counts in groups.items():
            if reason in ("等合并", "可领取"):
                parts.append(f"{reason} {sum(counts.values())} 条")
            else:
                parts.append(reason + " " + "、".join(f"{name} {n}条" for name, n in counts.items()))
        return "，".join(parts)

    def _pick(self):
        """锁内评估。先选可核验候选，每连续三条后给详情预读一次机会。"""
        ready = self._ready
        states, best = {}, {}
        # 先停放暂不可领取的候选，避免占满就绪区。延期区由上游按 source_depth 限制。
        for _ in range(len(ready.queue)):
            item = ready.queue[0]
            if item is not None and self._reason(self._source(item), item, self._can_verify(item), states):
                self._deferred.append(ready.queue.popleft())
                ready.not_full.notify()
            else:
                ready.queue.rotate(-1)
        for items in (self._deferred, ready.queue):
            for index, item in enumerate(items):
                if item is None:
                    if not best:
                        return items, index
                    break
                source = self._source(item)
                local = self._can_verify(item)
                if items is self._deferred and self._reason(source, item, local, states):
                    continue
                # 同一优先级内轮换来源，同一来源保留候选顺序。
                last = self._last_pick.get((local, source), 0)
                if local not in best or last < best[local][0]:
                    best[local] = (last, source, items, index)
        if not best:
            return None
        local = True in best and (False not in best or self._verified_streak < _VERIFY_BURST)
        _, source, items, index = best[local]
        self._turn += 1
        self._last_pick[local, source] = self._turn
        self._verified_streak = self._verified_streak + 1 if local else 0
        return items, index

    def put(self, item, block=True, timeout=None):
        return self._ready.put(item, block, timeout)

    def empty(self):
        with self._ready.mutex:
            return not self._ready.queue and not self._deferred

    def qsize(self):
        with self._ready.mutex:
            return len(self._ready.queue) + len(self._deferred)

    def get(self, block=True, timeout=None):
        if timeout is not None and timeout < 0:
            raise ValueError("timeout must be non-negative")
        deadline = None if timeout is None else time.monotonic() + timeout
        ready = self._ready
        with ready.not_empty:
            while True:
                pick = self._pick()
                if pick is not None:
                    items, index = pick
                    result = items[index]
                    del items[index]
                    if self._track and result is not None:
                        self._inflight[self._source(result)] += 1
                    ready.not_full.notify()
                    return result
                remaining = None if deadline is None else deadline - time.monotonic()
                if not block or (remaining is not None and remaining <= 0):
                    raise queue.Empty
                # 冷却成功探测由其他线程完成，没有队列写入，也需能醒来。
                ready.not_empty.wait(0.2 if remaining is None else min(0.2, remaining))
