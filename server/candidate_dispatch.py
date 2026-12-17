"""列表按来源并行，浏览器、分页生成器的创建、读取和关闭均在同一线程。"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, closing
from threading import BoundedSemaphore, Event, Lock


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


def parallel_batches(sources, limit, stream, cancelled, activity, failure, close_browser, start_round):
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
        while live and not cancelled():
            start_round()
            gate = Round(len(live))
            pending = {}
            for key in live:
                future = pools[key].submit(read, key)
                future.add_done_callback(gate.finished)
                pending[future] = key
            results = {}
            for future in as_completed(pending):
                if cancelled():
                    return
                key = pending[future]
                try:
                    results[key] = future.result()
                except Exception as exc:
                    failure(key, f"读取异常（{type(exc).__name__}），其他源继续")
                    results[key] = None
                partner = partners.get(key)
                if partner in live and partner not in results:
                    continue
                group = [s for s in live if s in (key, partner)]
                yield {s: results[s] for s in group}, gate.ready
            live = [s for s in live if results[s] is not None]
    finally:
        shutdown.set()
        cleanups = {k: pool.submit(close, k) for k, pool in pools.items()}
        for key, pool in pools.items():
            pool.shutdown(wait=True)
            try:
                cleanups[key].result()
            except Exception as exc:
                failure(key, f"关闭异常（{type(exc).__name__}）")
