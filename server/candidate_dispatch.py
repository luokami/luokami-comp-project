"""列表按来源并行，浏览器、分页生成器的创建、读取和关闭均在同一线程。"""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED, Future
from contextlib import ExitStack, closing
from threading import Event, Lock
import time

from .source_recovery import Cooling


class CandidatePage(list):
    """先用整页核对重复房源，派发线程将溢出的优选卡片交还原来源。"""
    def __init__(self, cards):
        super().__init__(cards)
        self.remaining = []


def admit_cards(group, cards, size):
    # 来源生成器在 yield 处挂起，直到本轮派发完毕才会恢复。
    counts = {}
    for card in cards:
        key = card["source"]
        counts[key] = counts.get(key, 0) + 1
        if counts[key] <= size:
            yield card
        else:
            group[key].remaining.append(card)


def page_batches(source, cards, outstanding, cancelled, *, size, failed=lambda _: False):
    """同站上一批清空后才给出下一批，等待时将列表线程让给其他站点。"""
    if cancelled() or failed(source):
        return False
    page = CandidatePage(cards)
    yield page
    rest = page.remaining
    for start in range(0, len(rest), size):
        while not cancelled() and outstanding(source):
            yield Cooling(source, time.monotonic() + 0.5, "候选充足", 0)
        if cancelled() or failed(source):
            return False
        yield CandidatePage(rest[start:start + size])
    return True


class _PagePriority:
    """连续三页没有新候选时让出一轮。只在可读来源间调度，不改变站点冷却。"""
    def __init__(self):
        self.empty = {}
        self.yielded = set()
        self.last = {}
        self.turn = 0

    def observe(self, key, batch):
        if batch is not None:
            self.empty[key] = 0 if batch else self.empty.get(key, 0) + 1
            self.yielded.discard(key)

    def select(self, ready, slots):
        # 同级按上次读取顺序轮转。只给本来能分到名额的低优先级来源记一次让行。
        ordered = sorted(ready, key=lambda key: self.last.get(key, 0))
        if any(self.empty.get(key, 0) < 3 for key in ordered):
            defer = {key for key in ordered if self.empty.get(key, 0) >= 3 and key not in self.yielded}
            self.yielded.update(defer.intersection(ordered[:slots]))
            ordered = [key for key in ordered if key not in defer]
        chosen = ordered[:slots]
        for key in chosen:
            self.turn += 1
            self.last[key] = self.turn
        return chosen


def _eligible(live, cooling, cancelled, clock, pause, recovery, finish_idle=None):
    """冷却不占浏览器读取名额；全部冷却时等待最早的探测时间。"""
    while not cancelled():
        now = clock()
        due = [s for s in live if (cooling.get(s, 0) <= now
                                  or (recovery is not None and recovery.failure(s) is not None
                                      and not getattr(recovery, "background", False)))]
        if finish_idle and finish_idle():
            return []
        if due:
            return due
        pause(min(0.2, max(0, min(cooling[s] for s in live) - now)))
    return []


def serial_batches(sources, stream, sessions, cancelled, activity, failure,
                   *, clock=time.monotonic, pause=time.sleep, recovery=None, finish_idle=None):
    live = {s: stream(s, sessions) for s in sources}
    cooling = {}
    priority = _PagePriority()
    try:
        while live and not cancelled():
            results = {}
            waiting = _eligible(list(live), cooling, cancelled, clock, pause, recovery, finish_idle)
            if not waiting:
                return
            waiting = priority.select(waiting, len(waiting))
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
                        if result.reason not in ("后台检测等待", "候选充足") and gate.holds(result, clock):
                            continue
                        results[key] = result
                        waiting.remove(key)
                        gate.finished(None)
                        continue
                    cooling.pop(key, None)
                    priority.observe(key, result)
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
        self._cooling_until = {}
        self._cooling_decisions = {}

    def holds(self, cooling, clock):
        # 短暂退避允许同套间资料汇合；反复锁忙共用一次宽限，不能无限续等。
        with self._lock:
            if cooling not in self._cooling_decisions:
                now = clock()
                deadline = self._cooling_until.setdefault(cooling.source, now + 1)
                self._cooling_decisions[cooling] = cooling.resume_at <= deadline and now < deadline
            return self._cooling_decisions[cooling]

    def finished(self, future):
        with self._lock:
            self._remaining -= 1
            if not self._remaining:
                self.ready.set()


class BatchReady:
    """只给在途卡片短暂的交叉核对时间。慢页、满队列均不会阻止核验。"""
    def __init__(self, pending, grace=0.8):
        self._pending = tuple(pending)
        self._until = time.monotonic() + grace

    def is_set(self):
        return time.monotonic() >= self._until or all(item.done() for item in self._pending)

    def wait(self, timeout=None):
        if not self.is_set():
            left = max(0, self._until - time.monotonic())
            wait(self._pending, timeout=left if timeout is None else min(left, timeout))
        return self.is_set()


def parallel_batches(sources, limit, stream, cancelled, activity, failure, close_browser, start_round,
                     *, clock=time.monotonic, pause=time.sleep, recovery=None, can_read=None, finish_idle=None):
    """每站最多读取一页，先返回的先派发，各站独立补货。"""
    priority = _PagePriority()
    shutdown = Event()
    partners = {"cityfeet": "loopnet", "commercialsearch": "commercialcafe"}
    partners.update({v: k for k, v in partners.items()})
    # 单线程执行器确保 Playwright 的同步对象绝不跨线程。
    pools = {key: ThreadPoolExecutor(1, thread_name_prefix="listing-" + key) for key in sources}
    sessions = {key: ExitStack() for key in sources}
    readers = {key: sessions[key].enter_context(closing(stream(key, sessions[key]))) for key in sources}

    def read(key):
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
        cooling, pending, buffered = {}, {}, {}
        # 独立完成信号不持有整页图片。短暂退避后仍可在同一核对窗口内补齐证据。
        signals = {}
        start_round()
        while live and not cancelled():
            now = clock()
            ready = []
            for key in live:
                if key in pending or key in buffered:
                    continue
                if finish_idle and (pending or buffered) and priority.empty.get(key, 0) >= 3:
                    # 等待同轮慢来源交付，避免多个空来源交替抢读而一直无法检查换城。
                    if key in signals:
                        signals.pop(key).set_result(None)
                    continue
                if cooling.get(key, 0) > now and not (recovery and recovery.failure(key)
                        and not getattr(recovery, "background", False)):
                    continue
                if can_read is not None and not can_read(key):
                    if key in signals:
                        signals.pop(key).set_result(None)
                    continue
                ready.append(key)
                # 已可读但尚未取得线程名额的页面也属于本轮交叉核对。
                signals.setdefault(key, Future())
            if not pending and not buffered and finish_idle and finish_idle():
                return
            # 提交前分配名额，避免已经排队的低优先级读取挡住其他来源。
            for key in priority.select(ready, limit - len(pending)):
                pending[key] = pools[key].submit(read, key)
            queued = set(ready).difference(pending)

            # 等待互补来源短暂汇合，排队和读取共用一个窗口，冷却不延长等待。
            if pending:
                wait(tuple(pending.values()), timeout=0.05 if buffered else 0.15,
                     return_when=FIRST_COMPLETED)
            elif not buffered:
                due = [at for at in cooling.values() if at > now]
                pause(min(0.15, min(due) - now) if due else 0.1)
                continue
            if cancelled():
                return
            for key, future in list(pending.items()):
                if not future.done():
                    continue
                del pending[key]
                try:
                    result = future.result()
                except Exception as exc:
                    failure(key, f"读取异常（{type(exc).__name__}），其他源继续")
                    result = None
                if not isinstance(result, Cooling) or result.resume_at - clock() > 0.8:
                    signals.pop(key).set_result(None)
                if isinstance(result, Cooling):
                    cooling[key] = result.resume_at
                    continue
                cooling.pop(key, None)
                priority.observe(key, result)
                buffered[key] = (result, time.monotonic())
            for key in list(buffered):
                if key not in buffered:
                    continue
                batch, received = buffered[key]
                partner = partners.get(key)
                if batch and (partner in pending or partner in queued) and time.monotonic() - received < 0.35:
                    continue
                group = {k: buffered.pop(k)[0] for k in live if k in (key, partner) and k in buffered}
                for k, value in group.items():
                    if value is None:
                        live.remove(k)
                # 退避结束后留少量解析时间，但慢页最多占用 0.8 秒的核对窗口。
                grace = 0.8
                if signals and not pending and not queued:
                    remaining = max(cooling.get(k, 0) for k in signals) - clock()
                    grace = min(0.8, max(0.4, remaining + 0.15))
                yield group, BatchReady(signals.values(), grace=grace)
    finally:
        shutdown.set()
        cleanups = {k: pool.submit(close, k) for k, pool in pools.items()}
        for key, pool in pools.items():
            pool.shutdown(wait=True)
            try:
                cleanups[key].result()
            except Exception as exc:
                failure(key, f"关闭异常（{type(exc).__name__}）")
