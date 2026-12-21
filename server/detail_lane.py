"""固定线程的只读详情会话；失去响应的读取不能阻塞任务停止和进程退出。"""
from concurrent.futures import Future
import queue
import threading

_owners = {}
_owners_lock = threading.Lock()


class DetailLane:
    @property
    def closed(self):
        return self._closed

    def __init__(self, name, cleanup, *, resource=None):
        self._queue = queue.Queue()
        self._lock = threading.Lock()
        self._closed = False
        self._cleanup = cleanup
        self._resource = resource
        self.thread = threading.Thread(target=self._run, name=name, daemon=True)
        with _owners_lock:
            if resource is not None and resource in _owners:
                raise RuntimeError("该浏览器配置的旧读取尚未退出")
            if resource is not None:
                _owners[resource] = self
            try:
                self.thread.start()
            except Exception:
                if resource is not None:
                    _owners.pop(resource, None)
                raise

    def submit(self, fn):
        with self._lock:
            if self._closed:
                raise RuntimeError("详情会话已经关闭")
            future = Future()
            self._queue.put((future, fn))
            return future

    def _run(self):
        try:
            while True:
                job = self._queue.get()
                if job is None:
                    return
                future, fn = job
                with self._lock:
                    if self._closed:
                        future.cancel()
                        continue
                if not future.set_running_or_notify_cancel():
                    continue
                try:
                    value = fn()
                except BaseException as exc:
                    if not future.done():
                        future.set_exception(exc)
                else:
                    # 等待方已超时/取消时，迟到的结果不能被下一候选采用。
                    if not future.done():
                        future.set_result(value)
        finally:
            try:
                self._cleanup()
            finally:
                with _owners_lock:
                    if self._resource is not None and _owners.get(self._resource) is self:
                        _owners.pop(self._resource, None)

    def close(self, timeout=0):
        with self._lock:
            if not self._closed:
                self._closed = True
                while True:
                    try:
                        pending = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if pending is not None:
                        pending[0].cancel()
                self._queue.put(None)
        self.thread.join(timeout=max(0, timeout))
