"""只为采集浏览器启动 Playwright 驱动，不加载项目配置和业务库。"""
import ctypes
from ctypes import wintypes as w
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


def _run_driver():
    from playwright._impl._driver import compute_driver_executable

    node, cli = compute_driver_executable()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel.GetStdHandle.restype = user.CreateDesktopW.restype = w.HANDLE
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
        info = _ProcessInfo()
        command = ctypes.create_unicode_buffer(subprocess.list2cmdline([node, cli, "run-driver"]))
        if not kernel.CreateProcessW(node, command, None, None, True, subprocess.CREATE_NO_WINDOW,
                                     None, None, ctypes.byref(startup), ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        process = w.HANDLE(info.process)
        kernel.CloseHandle(w.HANDLE(info.thread))
        try:
            # 直接继承 Playwright 的标准管道。上游关闭输入后驱动按正常协议退出。
            code = w.DWORD()
            if (kernel.WaitForSingleObject(process, -1) != 0
                    or not kernel.GetExitCodeProcess(process, ctypes.byref(code))):
                raise ctypes.WinError(ctypes.get_last_error())
            return code.value
        finally:
            kernel.CloseHandle(process)
    finally:
        user.CloseDesktop(w.HANDLE(desktop))


if __name__ == "__main__" and sys.argv[1:] == ["run-driver"]:
    raise SystemExit(_run_driver())
