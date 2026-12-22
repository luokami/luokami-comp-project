"""验证驱动作业覆盖、异常退出和服务关闭，不接触运行中任务。"""
import ctypes
import os
import subprocess
import unittest
from unittest.mock import Mock, call, patch

from server import browser_driver as driver


class DriverJobTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, PROPERTY_BROWSER_OWNER_PID="720"))
        self.enterContext(patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True))
        self.enterContext(patch.object(ctypes, "WinError", return_value=OSError("failure"), create=True))
        self.enterContext(patch.object(ctypes, "get_last_error", return_value=5, create=True))
        self.kernel = kernel = Mock()
        kernel.OpenProcess.return_value = 711
        kernel.WaitForSingleObject.return_value = driver._WAIT_TIMEOUT
        kernel.CreateJobObjectW.return_value = 710
        kernel.SetInformationJobObject.return_value = True
        kernel.AssignProcessToJobObject.return_value = True
        kernel.ResumeThread.return_value = 1
        kernel.WaitForMultipleObjects.return_value = 1

        def spawn(*args):
            self.assertTrue(args[5] & driver._CREATE_SUSPENDED)
            args[-1]._obj.process, args[-1]._obj.thread = 712, 713
            return True
        kernel.CreateProcessW.side_effect = spawn

    def launch(self):
        return driver._owned_driver(self.kernel, driver._StartupInfo(), "node", "driver")

    def test_parent_exit_releases_job_without_waiting_for_pipe(self):
        self.assertEqual(self.launch(), 0)
        self.kernel.OpenProcess.assert_called_once_with(0x00100000, False, 720)
        self.kernel.CreateJobObjectW.assert_called_once_with(None, None)
        job, kind, limits, size = self.kernel.SetInformationJobObject.call_args.args
        self.assertEqual((job, kind, limits._obj.basic.flags, size),
                         (710, 9, 0x2000, ctypes.sizeof(driver._ExtendedLimit)))
        self.kernel.assert_has_calls([call.AssignProcessToJobObject(710, 712),
                                      call.ResumeThread(713), call.CloseHandle(713)])
        self.assertEqual(list(self.kernel.WaitForMultipleObjects.call_args.args[1]), [712, 711])
        self.kernel.GetExitCodeProcess.assert_not_called()
        self.assertEqual(self.kernel.CloseHandle.call_args_list,
                         [call(713), call(712), call(710), call(711)])

    def test_assignment_failure_cleans_unowned_suspended_child(self):
        self.kernel.AssignProcessToJobObject.return_value = False
        with self.assertRaises(OSError):
            self.launch()
        self.kernel.TerminateProcess.assert_called_once_with(712, 1)
        self.kernel.ResumeThread.assert_not_called()
        self.assertEqual(self.kernel.CloseHandle.call_args_list,
                         [call(713), call(712), call(710), call(711)])

    def test_resume_failure_releases_bound_job(self):
        self.kernel.ResumeThread.return_value = 0xFFFFFFFF
        with self.assertRaises(OSError):
            self.launch()
        self.kernel.WaitForMultipleObjects.assert_not_called()
        self.kernel.CloseHandle.assert_any_call(710)

    def test_parent_already_gone_starts_no_driver(self):
        self.kernel.WaitForSingleObject.return_value = 0
        with self.assertRaises(RuntimeError):
            self.launch()
        self.kernel.CreateProcessW.assert_not_called()
        self.kernel.CloseHandle.assert_called_once_with(711)

    def test_normal_driver_exit_preserves_status(self):
        self.kernel.WaitForMultipleObjects.return_value = 0
        def exited(process, status):
            status._obj.value = 12
            return True
        self.kernel.GetExitCodeProcess.side_effect = exited
        self.assertEqual(self.launch(), 12)
        self.kernel.CloseHandle.assert_any_call(710)
