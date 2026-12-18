"""协会目录只使用已验证的项目网络和标准浏览器，不影响正在采集的标签页。"""
from contextlib import contextmanager
from threading import Lock

from .. import browser, proxy_runtime

_lock = Lock()


@contextmanager
def page(stopped=lambda: False):
    if proxy_runtime.status()["state"] != "ready":
        raise RuntimeError("目录查询网络未就绪")
    while not _lock.acquire(timeout=.25):
        if stopped():
            raise RuntimeError("目录查询已停止")
    try:
        if stopped():
            raise RuntimeError("目录查询已停止")
        # 独立邮箱补全没有采集工人负责关闭驱动，须在本线程收尾。
        standalone = browser._state().pw is None
        pg = None
        try:
            pg = browser.new_page_in("edge_profile_associations", standard_edge=True)
            yield pg
        finally:
            if pg is not None:
                browser.safe_close(pg)
            if standalone:
                browser.close_current()
    finally:
        _lock.release()
