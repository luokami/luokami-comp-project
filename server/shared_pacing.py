"""每个房源站点一把非阻塞文件锁；文件只存 UTC 时间戳，不存 URL、账号或代理。

共享依赖所有实例访问同一目录且文件系统支持互斥锁。各自独立的数据目录
不会自动组成网络服务。进程退出时操作系统关闭文件并释放锁。
"""
import errno
import logging
import math
import os
import struct
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Callable

from . import config

if os.name == "nt":
    import msvcrt
else:
    import fcntl


_SITES = {"crexi", "loopnet", "cityfeet", "commercialcafe", "commercialsearch", "officespace", "cbre"}
_RECORD = struct.Struct("!ddd")  # 最近一次开始、允许下次开始、拒绝后的冷却截止
_MAX_WAIT = 900.0


@dataclass
class _State:
    lock: Lock = field(default_factory=Lock)
    started: float = -math.inf
    earliest: float = -math.inf
    cooldown: float = -math.inf
    seen: bytes = b""
    warned: bool = False


_local = {}
_local_lock = Lock()


def _open_locked(path):
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, flags, 0o600)
    try:
        if os.name == "nt":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or getattr(exc, "winerror", 0) == 33:
            return None
        raise
    return fd


@dataclass
class Slot:
    acquired: bool = False
    wait: float = 0.2
    shared: bool = False
    cooling: bool = False
    _extend: Callable[[float], None] | None = field(default=None, repr=False)

    def cooldown(self, seconds):
        """仅持有本次读取许可时可延长冷却，不能缩短已登记的期限。"""
        if self._extend is None:
            raise RuntimeError("未持有站点读取许可")
        self._extend(min(_MAX_WAIT, max(0.0, seconds)))


class SharedPacing:
    def __init__(self, directory=None, *, clock=time.monotonic, wall_clock=time.time):
        if directory is None:
            directory = False if str(config.DB_PATH) == ":memory:" else config.DATA_DIR
        self._clock, self._wall = clock, wall_clock
        self._directory = Path(directory).absolute() / "source_pacing" if directory is not False else None
        if self._directory is None:
            self._states = {key: _State() for key in _SITES}
        else:
            with _local_lock:
                self._states = _local.setdefault(self._directory, {key: _State() for key in _SITES})

    @contextmanager
    def try_acquire(self, source, min_gap):
        state = self._states[source]
        gap = max(0.0, min(float(min_gap), _MAX_WAIT))
        slot = Slot(shared=self._directory is not None)
        if not state.lock.acquire(blocking=False):
            yield slot
            return
        fd = None

        def degraded():
            slot.shared = False
            if not state.warned:
                logging.getLogger(__name__).warning("%s 共享限速文件不可用，已降级为本进程限速", source)
                state.warned = True

        def publish():
            if fd is None or not slot.shared:
                return
            offset = self._wall() - self._clock()
            raw = _RECORD.pack(state.started + offset, state.earliest + offset,
                               state.cooldown + offset if math.isfinite(state.cooldown) else 0)
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                if os.write(fd, raw) != len(raw):
                    raise OSError("限速文件未完整写入")
                state.seen = raw
            except OSError:
                degraded()

        def extend(seconds):
            deadline = self._clock() + seconds
            if seconds > 0 and deadline > state.cooldown:
                state.cooldown = deadline
                publish()

        try:
            if self._directory is not None:
                try:
                    fd = _open_locked(self._directory / (source + ".lock"))
                    raw = os.read(fd, _RECORD.size) if fd is not None else b""
                except OSError:
                    degraded()
                    raw = b""
                if slot.shared and fd is None:
                    yield slot
                    return
                if raw != state.seen and len(raw) == _RECORD.size:
                    # 每个远端版本只换算一次。系统时钟回拨或文件异常不能无限推后本地截止。
                    state.seen = raw
                    wall, now = self._wall(), self._clock()
                    start, earliest, cooldown = _RECORD.unpack(raw)
                    if all(math.isfinite(x) and x >= 0 for x in (start, earliest, cooldown)):
                        state.started = max(state.started, now + min(0.0, start - wall))
                        state.earliest = max(state.earliest, now + min(_MAX_WAIT, earliest - wall))
                        state.cooldown = max(state.cooldown, now + min(_MAX_WAIT, cooldown - wall))
            now = self._clock()
            delay = max(state.earliest, state.started + gap, state.cooldown) - now
            if delay > 0:
                slot.wait = min(delay, _MAX_WAIT)
                slot.cooling = state.cooldown > now
            else:
                state.started, state.earliest, state.cooldown = now, now + gap, -math.inf
                slot.acquired, slot.wait, slot._extend = True, 0.0, extend
                publish()
                yield slot
                return
        finally:
            slot._extend = None
            try:
                if fd is not None:
                    os.close(fd)
            except OSError:
                degraded()
            finally:
                state.lock.release()
        yield slot
