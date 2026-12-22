"""只为采集浏览器启动 Playwright 驱动，不加载项目配置和业务库。"""
import ctypes
from ctypes import wintypes as w
from contextlib import ExitStack
import os
import subprocess
import sys
import uuid


class _StartupInfo(ctypes.Structure):
    _fields_ = [("cb", w.DWORD), ("lpReserved", w.LPWSTR), ("lpDesktop", w.LPWSTR),
                ("lpTitle", w.LPWSTR), ("dwX", w.DWORD), ("dwY", w.DWORD),
                ("dwXSize", w.DWORD), ("dwYSize", w.DWORD), ("dwXCountChars", w.DWORD),
                ("dwYCountChars", w.DWORD), ("dwFillAttribute", w.DWORD), ("dwFlags", w.DWORD),
                ("wShowWindow", w.WORD), ("cbReserved2", w.WORD), ("lpReserved2", w.LPVOID),
                ("hStdInput", w.HANDLE), ("hStdOutput", w.HANDLE), ("hStdError", w.HANDLE)]


class _ProcessInfo(ctypes.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


class _BasicLimit(ctypes.Structure):
    _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                ("flags", w.DWORD), ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t),
                ("process_count", w.DWORD), ("affinity", ctypes.c_size_t),
                ("priority", w.DWORD), ("scheduling", w.DWORD)]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [("basic", _BasicLimit), ("io_counters", ctypes.c_uint64 * 6),
                ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]


_KILL_ON_JOB_CLOSE = 0x2000
_JOB_EXTENDED_LIMIT = 9
_CREATE_SUSPENDED = 0x4
_SYNCHRONIZE = 0x00100000
_WAIT_TIMEOUT = 258
_INFINITE = 0xFFFFFFFF


def _declare_api(kernel, user):
    # 64 位 Windows 句柄必须保持指针宽度，尤其是非继承的作业及服务句柄。
    user.CreateDesktopW.argtypes = [w.LPCWSTR, w.LPCWSTR, w.LPVOID, w.DWORD, w.DWORD, w.LPVOID]
    user.CreateDesktopW.restype = w.HANDLE
    user.CloseDesktop.argtypes = [w.HANDLE]
    kernel.GetStdHandle.argtypes = [w.DWORD]
    kernel.GetStdHandle.restype = w.HANDLE
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.CreateJobObjectW.argtypes = [w.LPVOID, w.LPCWSTR]
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel.CreateProcessW.argtypes = [w.LPCWSTR, w.LPWSTR, w.LPVOID, w.LPVOID, w.BOOL, w.DWORD,
                                     w.LPVOID, w.LPCWSTR, ctypes.POINTER(_StartupInfo),
                                     ctypes.POINTER(_ProcessInfo)]
    kernel.ResumeThread.argtypes = [w.HANDLE]
    kernel.ResumeThread.restype = w.DWORD
    kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    kernel.WaitForSingleObject.restype = w.DWORD
    kernel.WaitForMultipleObjects.argtypes = [w.DWORD, ctypes.POINTER(w.HANDLE), w.BOOL, w.DWORD]
    kernel.WaitForMultipleObjects.restype = w.DWORD
    kernel.GetExitCodeProcess.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
    kernel.TerminateProcess.argtypes = [w.HANDLE, w.UINT]
    kernel.CloseHandle.argtypes = [w.HANDLE]


def _owned_driver(kernel, startup, node, cli):
    with ExitStack() as handles:
        owner_pid = os.environ.get("PROPERTY_BROWSER_OWNER_PID")
        owner = None
        if owner_pid is not None:
            owner = kernel.OpenProcess(_SYNCHRONIZE, False, int(owner_pid))
            if not owner:
                raise ctypes.WinError(ctypes.get_last_error())
            handles.callback(kernel.CloseHandle, owner)
            if kernel.WaitForSingleObject(owner, 0) != _WAIT_TIMEOUT:
                raise RuntimeError("采集服务已退出或无法监控")

        # 作业句柄只由本启动器持有。驱动崩溃或启动器被强制终止时，Windows 也会清理子树。
        job = kernel.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        handles.callback(kernel.CloseHandle, job)
        limits = _ExtendedLimit()
        limits.basic.flags = _KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(job, _JOB_EXTENDED_LIMIT,
                                              ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())

        info = _ProcessInfo()
        command = ctypes.create_unicode_buffer(subprocess.list2cmdline([node, cli, "run-driver"]))
        flags = subprocess.CREATE_NO_WINDOW | _CREATE_SUSPENDED
        if not kernel.CreateProcessW(node, command, None, None, True, flags, None, None,
                                     ctypes.byref(startup), ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        handles.callback(kernel.CloseHandle, info.process)
        try:
            # Node 的首条指令也在作业内执行，不让浏览器抢在归属登记前启动。
            if not kernel.AssignProcessToJobObject(job, info.process):
                error = ctypes.WinError(ctypes.get_last_error())
                kernel.TerminateProcess(info.process, 1)
                raise error
            if kernel.ResumeThread(info.thread) == _INFINITE:
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(info.thread)
        watched = [info.process] if owner is None else [info.process, owner]
        wait = kernel.WaitForMultipleObjects(len(watched), (w.HANDLE * len(watched))(*watched),
                                             False, _INFINITE)
        if owner is not None and wait == 1:
            return 0
        code = w.DWORD()
        if wait != 0 or not kernel.GetExitCodeProcess(info.process, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        return code.value


def _run_driver():
    from playwright._impl._driver import compute_driver_executable

    node, cli = compute_driver_executable()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user = ctypes.WinDLL("user32", use_last_error=True)
    _declare_api(kernel, user)
    # 不切换输入桌面。Node 和它创建的所有有头窗口都留在同一独立桌面。
    name = "PropertyBrowser-" + uuid.uuid4().hex
    desktop = user.CreateDesktopW(name, None, None, 0, 0x01FF, None)
    if not desktop:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        startup = _StartupInfo(
            cb=ctypes.sizeof(_StartupInfo), lpDesktop=name,
            dwFlags=subprocess.STARTF_USESTDHANDLES | subprocess.STARTF_USESHOWWINDOW,
            wShowWindow=subprocess.SW_HIDE, hStdInput=kernel.GetStdHandle(-10),
            hStdOutput=kernel.GetStdHandle(-11), hStdError=kernel.GetStdHandle(-12))
        return _owned_driver(kernel, startup, node, cli)
    finally:
        user.CloseDesktop(w.HANDLE(desktop))


if __name__ == "__main__" and sys.argv[1:] == ["run-driver"]:
    raise SystemExit(_run_driver())
