"""挂牌原图及补图共享页面许可。排队时不持有文件锁。"""
from contextlib import contextmanager
import time

from .shared_pacing import VENDOR_OF
from .source_reads import _GAPS, _VENDOR_GAPS
from .source_recovery import _retry_after


class PhotoPacing:
    def __init__(self, source, pacing, *, page=False, clock=time.monotonic):
        self.source = source
        self.pacing = pacing
        self.clock = clock
        self.vendor = VENDOR_OF.get(source)
        # 单次补抓按整页间隔。原图每次（含重试）间隔至少两秒，仍遵守上一页留下的间隔。
        self.gap = _GAPS.get(source, 5) if page else 2.0
        self.vendor_gap = _VENDOR_GAPS.get(self.vendor, 0) if page else 2.0
        # 下载整组共用等待预算，不对每张图重新计时。网络耗时另由请求超时限制。
        self.remaining = 15.0 if page else 35.0
        self.reason = ""

    @contextmanager
    def acquire(self, cancelled, sleep):
        if not self.source:
            yield None
            return
        started = self.clock()
        while not cancelled():
            with self.pacing.try_acquire(self.source, self.gap, vendor=self.vendor,
                                         vendor_gap=self.vendor_gap) as slot:
                if slot.acquired:
                    self.remaining -= self.clock() - started
                    yield slot
                    return
                if slot.cooling:
                    self.reason = "source_cooldown"
                    break
                delay = slot.wait
            if self.clock() - started + delay > self.remaining:
                self.reason = "photo_queue_timeout"
                break
            sleep(delay)
        self.reason = self.reason or "cancelled"
        yield None


def cool_down(slot, retry_after=None):
    slot.cooldown(max(180, _retry_after(retry_after, time.time)))
