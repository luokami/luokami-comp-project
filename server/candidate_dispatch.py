"""列表按来源并行，浏览器、分页生成器的创建、读取和关闭均在同一线程。"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, closing
from threading import BoundedSemaphore, Event, Lock
import time

from .source_recovery import Cooling


def _eligible(live, cooling, cancelled, clock, pause, recovery):
    """冷却不占浏览器读取名额；全部冷却时等待最早的探测时间。"""
    while not cancelled():
        now = clock()
        due = [s for s in live if (cooling.get(s, 0) <= now
                                  or (recovery is not None and recovery.failure(s) is not None))]
        if due:
            return due
        pause(min(0.2, max(0, min(cooling[s] for s in live) - now)))
    return []


def serial_batches(sources, stream, sessions, cancelled, activity, failure,
                   *, clock=time.monotonic, pause=time.sleep, recovery=None):
    live = {s: stream(s, sessions) for s in sources}
    cooling = {}
    try:
        while live and not cancelled():
            results = {}
            waiting = list(live)
            gate = Round(len(waiting))
            while waiting and not cancelled():
                group = {}
                for key in _eligible(waiting, cooling, cancelled, clock, pause, recovery):
                    if cancelled():
                        return
                    activity(key, True)
                    try:
                        result = next(live[key], None)
                    except Exception as exc:
                        failure(key, f"读取异常（{type(exc).__name__}），其他源继续")
                        result = None
                    finally:
                        activity(key, False)
                    if isinstance(result, Cooling):
                        cooling[key] = result.resume_at
                        continue
                    cooling.pop(key, None)
                    results[key] = group[key] = result
                    waiting.remove(key)
                    gate.finished(None)
                if group:
                    yield group, gate.ready
            live = {key: reader for key, reader in live.items()
                    if key not in results or results[key] is not None}
    finally:
        for reader in live.values():
            reader.close()


class Round:
    """由读取线程发出完成信号，不能依赖可能阻塞在满队列上的派发线程。"""
    def __init__(self, count):
        self.ready = Event()
        self._remaining = count
        self._lock = Lock()

    def finished(self, future):
        with self._lock:
            self._remaining -= 1
            if not self._remaining:
                self.ready.set()


def parallel_batches(sources, limit, stream, cancelled, activity, failure, close_browser, start_round,
                     *, clock=time.monotonic, pause=time.sleep, recovery=None):
    """每站最多一个在读批次。互补站点合并后再派发，其他站点按返回顺序派发。"""
    slots = BoundedSemaphore(limit)
    shutdown = Event()
    partners = {"cityfeet": "loopnet", "commercialsearch": "commercialcafe"}
    partners.update({v: k for k, v in partners.items()})
    # 单线程执行器确保 Playwright 的同步对象绝不跨线程。
    pools = {key: ThreadPoolExecutor(1, thread_name_prefix="listing-" + key) for key in sources}
    sessions = {key: ExitStack() for key in sources}
    readers = {key: sessions[key].enter_context(closing(stream(key, sessions[key]))) for key in sources}

    def read(key):
        with slots:
            if shutdown.is_set() or cancelled():
                return None
            activity(key, True)
            try:
                return next(readers[key], None)
            finally:
                activity(key, False)

    def close(key):
        try:
            sessions[key].close()
        finally:
            close_browser()

    try:
        live = list(sources)
        cooling = {}
        while live and not cancelled():
            start_round()
            gate = Round(len(live))
            results = {}
            waiting = list(live)
            emitted = set()

            def finished(future, gate=gate):
                try:
                    cooling_result = isinstance(future.result(), Cooling)
                except BaseException:
                    cooling_result = False
                if not cooling_result:
                    gate.finished(future)

            while waiting and not cancelled():
                eligible = _eligible(waiting, cooling, cancelled, clock, pause, recovery)
                if not eligible:
                    return
                pending = {}
                for key in eligible:
                    future = pools[key].submit(read, key)
                    future.add_done_callback(finished)
                    pending[future] = key
                for future in as_completed(pending):
                    if cancelled():
                        return
                    key = pending[future]
                    try:
                        results[key] = future.result()
                    except Exception as exc:
                        failure(key, f"读取异常（{type(exc).__name__}），其他源继续")
                        results[key] = None
                    if isinstance(results[key], Cooling):
                        cooling[key] = results[key].resume_at
                    else:
                        cooling.pop(key, None)
                        waiting.remove(key)
                    partner = partners.get(key)
                    if partner in live and partner not in results:
                        continue
                    group = {s: results[s] for s in live if s in (key, partner) and s not in emitted
                             and not isinstance(results[s], Cooling)}
                    if group:
                        emitted.update(group)
                        yield group, gate.ready
            live = [s for s in live if s not in results or results[s] is not None]
    finally:
        shutdown.set()
        cleanups = {k: pool.submit(close, k) for k, pool in pools.items()}
        for key, pool in pools.items():
            pool.shutdown(wait=True)
            try:
                cleanups[key].result()
            except Exception as exc:
                failure(key, f"关闭异常（{type(exc).__name__}）")
