"""领取候选时略过正在冷却的来源，保留原候选且不消耗业务记录。"""
import queue
import time
from collections import deque


class SourceQueue:
    def __init__(self, recovery, default_source, maxsize=60, *, queue_factory=queue.Queue):
        self._ready = queue_factory(maxsize=maxsize)
        self._recovery = recovery
        self._default_source = default_source
        self._deferred = deque()

    def defer(self, candidate):
        with self._ready.not_empty:
            self._deferred.append(candidate)
            self._ready.not_empty.notify()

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
                # 把旧页中已排入的冷却候选移出有界就绪区，健康源仍能入队。
                for _ in range(len(ready.queue)):
                    item = ready.queue.popleft()
                    source = ((item or {}).get("source") or self._default_source).strip().lower()
                    if item is not None and self._recovery.peek(source) is not None:
                        self._deferred.append(item)
                        ready.not_full.notify()
                    else:
                        ready.queue.append(item)
                for items in (self._deferred, ready.queue):
                    for index, item in enumerate(items):
                        source = ((item or {}).get("source") or self._default_source).strip().lower()
                        ready_gate = (item or {}).get("_round_ready")
                        waiting_gate = (item or {}).get("_awaiting_round") and ready_gate is not None and not ready_gate.is_set()
                        if item is None or (not waiting_gate and self._recovery.peek(source) is None):
                            items.rotate(-index)
                            result = items.popleft()
                            items.rotate(index)
                            ready.not_full.notify()
                            return result
                remaining = None if deadline is None else deadline - time.monotonic()
                if not block or (remaining is not None and remaining <= 0):
                    raise queue.Empty
                # 冷却成功探测由其他线程完成，没有队列写入，也需能醒来。
                ready.not_empty.wait(0.2 if remaining is None else min(0.2, remaining))
