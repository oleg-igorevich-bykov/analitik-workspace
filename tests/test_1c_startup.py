import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from server.launcher import launch_client
from server.workplace import Workplace


class OneCStartupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = Workplace(Path(folder.name) / "history.sqlite")
        self.app.base_settings = {
            "connection": {"mode": "/S", "target": r"server\base", "version": "8.3"},
            "user": "", "password": "",
        }
        self.kit = Mock()
        self.kit.connected.is_set.return_value = False
        self.process = Mock()
        self.process.poll.return_value = None
        for target, value in (("Toolkit", self.kit), ("launch_client", self.process),
                              ("client_command", ["1cv8.exe", "ENTERPRISE"]),
                              ("client_windows", None)):
            patcher = patch("server.workplace." + target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_slow_start_waits_for_toolkit_and_metadata_while_client_is_running(self):
        elapsed = 0

        def delayed_poll(timeout):
            nonlocal elapsed
            elapsed += 150
            if elapsed == 300:
                self.assertEqual(self.app.session_status()["base_status"], "recovering")
            return elapsed >= 450

        def read_metadata(tool, args, *, wait_for_reply):
            self.assertEqual(tool, "get_metadata")
            self.assertTrue(self.app.session_status()["base_start_slow"])
            reply = Mock()
            reply.wait.side_effect = [False, True]
            wait_for_reply(reply)
            return {"success": True}

        self.kit.connected.wait.side_effect = delayed_poll
        self.kit.execute.side_effect = read_metadata
        with patch("server.workplace.time.monotonic", side_effect=lambda: elapsed):
            self.app.start_base("recovering")
        self.kit.execute.assert_called_once()
        self.assertEqual(self.app.session_status()["base_status"], "ready")
        self.assertFalse(self.app.session_status()["base_start_slow"])

    def test_client_exit_reports_failure_without_waiting_for_toolkit(self):
        self.kit.connected.wait.return_value = False
        self.process.poll.return_value = 1

        clock = iter((0, 1, 32))
        with (patch("server.workplace.time.monotonic", side_effect=lambda: next(clock)),
              self.assertRaisesRegex(ValueError, "1С завершила работу")):
            self.app.start_base("connecting")

        self.kit.execute.assert_not_called()
        self.assertEqual(self.app.session_status()["base_status"], "attention")

    def test_toolkit_can_connect_after_initial_client_exits(self):
        self.process.poll.return_value = 1
        self.kit.connected.wait.side_effect = [False, True]
        self.kit.connected.is_set.return_value = True

        def read_metadata(tool, args, *, wait_for_reply):
            reply = Mock()
            reply.wait.side_effect = [False, True]
            wait_for_reply(reply)
            return {"success": True}

        self.kit.execute.side_effect = read_metadata
        with patch("server.workplace.time.monotonic", return_value=100):
            self.kit.last_poll = 100
            self.app.start_base("connecting")
            self.assertTrue(self.app.base_alive())
        self.assertEqual(self.app.session_status()["base_status"], "ready")


@unittest.skipUnless(os.name == "nt", "Windows process groups")
class WindowsClientTests(unittest.TestCase):
    def test_replacement_client_stays_tracked_after_launcher_exits(self):
        import _winapi

        python = Path(sys._base_executable).with_name("pythonw.exe")
        if not python.is_file():
            self.skipTest("pythonw.exe unavailable")
        with tempfile.TemporaryDirectory() as folder:
            ready = Path(folder) / "child-pid"
            child = ("from pathlib import Path; import os, sys, time; "
                     "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(15)")
            parent = ("import subprocess, sys; subprocess.Popen([sys.executable, '-c', "
                      "sys.argv[1], sys.argv[2]]); sys.exit(1)")
            client = launch_client([str(python), "-c", parent, child, str(ready)])
            self.addCleanup(client.close)
            self.assertEqual(_winapi.WaitForSingleObject(client.handle, 5000), _winapi.WAIT_OBJECT_0)
            self.assertEqual(_winapi.GetExitCodeProcess(client.handle), 1)
            deadline = time.monotonic() + 5
            while not (ready.is_file() and ready.stat().st_size):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            pid = int(ready.read_text())
            self.assertIn(pid, client.pids())
            self.assertIsNone(client.poll())
            child_handle = _winapi.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            try:
                client.close()
                self.assertEqual(_winapi.WaitForSingleObject(child_handle, 5000), _winapi.WAIT_OBJECT_0)
            finally:
                _winapi.CloseHandle(child_handle)


if __name__ == "__main__":
    unittest.main()
