import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from filelock import FileLock

import launch_dashboard as launcher


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.run_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(launcher, "RUN", self.run_dir))
        self.spawn = self.enterContext(patch.object(launcher.subprocess, "Popen"))
        self.browse = self.enterContext(patch.object(launcher.webbrowser, "open"))
        self.enterContext(patch.object(launcher.time, "sleep"))

    def test_an_occupied_port_is_never_reused(self):
        with socket.socket() as other:
            other.bind((launcher.HOST, 0))
            other.listen()
            port = other.getsockname()[1]
            self.assertNotEqual(launcher.available_port(port), port)

    def test_second_click_opens_our_running_server_not_a_new_process(self):
        (self.run_dir / "port").write_text("8517")
        with FileLock(self.run_dir / "launcher.lock"), patch.object(launcher, "healthy", return_value=True):
            launcher.launch()
        self.spawn.assert_not_called()
        self.browse.assert_called_once_with("http://127.0.0.1:8517/")

    def test_stop_ignores_stale_state_and_never_targets_a_pid(self):
        (self.run_dir / "port").write_text("8501")
        launcher.launch(stop=True)
        self.spawn.assert_not_called()
        self.browse.assert_not_called()
        self.assertFalse((self.run_dir / "port").exists())

    def test_waits_for_health_and_binds_only_to_loopback(self):
        process = Mock(returncode=0)
        process.poll.side_effect = [None, 0, 0]
        self.spawn.return_value = process
        with patch.object(launcher, "available_port", return_value=8501), \
                patch.object(launcher, "healthy", side_effect=[False, True]) as status:
            launcher.launch()
        self.assertEqual(status.call_count, 2)
        self.assertIn("--server.address=127.0.0.1", self.spawn.call_args.args[0])
        self.assertEqual(self.spawn.call_args.kwargs["cwd"], launcher.ROOT)
        self.browse.assert_called_once_with("http://127.0.0.1:8501/")

    def test_start_failure_does_not_open_a_stale_url(self):
        self.spawn.return_value.poll.return_value = 1
        with patch.object(launcher, "healthy", return_value=False), self.assertRaises(RuntimeError):
            launcher.launch()
        self.browse.assert_not_called()
        self.assertFalse((self.run_dir / "port").exists())
