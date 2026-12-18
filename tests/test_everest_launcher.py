import importlib.util
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/start-meno-gemma26.py"
SPEC = importlib.util.spec_from_file_location("launcher", SCRIPT)
launcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(launcher)


class LauncherTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        lock = Path(temp.name) / "manager.lock"
        lock.touch()
        self.spawn = self.patch(launcher.subprocess, "Popen")
        self.query = self.patch(launcher.subprocess, "check_output")
        self.patch(launcher, "LOCK", lock)
        self.patch(launcher, "pinned", side_effect=[
            {"argv": ["python", "serve.py"]},
            {"env_overrides": {}},
            {"gpu": "GPU-test", "resident_pids": [12, 13]},
        ])
        self.ready = self.patch(launcher, "ready", return_value=False)
        self.relay = self.patch(launcher, "get", return_value=({"backend": "h100"}, "h100"))
        self.patch(sys, "argv", [str(SCRIPT)])
        self.patch(launcher.os, "umask")

    def patch(self, *args, **kwargs):
        patcher = mock.patch.object(*args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_no_second_instance(self):
        self.ready.return_value = True
        launcher.main()
        self.spawn.assert_not_called()

    def test_status_never_starts(self):
        sys.argv.append("--status")
        with self.assertRaisesRegex(SystemExit, "Not ready"):
            launcher.main()
        self.spawn.assert_not_called()

    def test_unknown_workload_even_with_free_memory(self):
        self.query.side_effect = [b"76000", b"12\n13\n99\n"]
        with self.assertRaisesRegex(SystemExit, "H100 busy"):
            launcher.main()
        self.spawn.assert_not_called()

    def test_no_memory(self):
        self.query.side_effect = [b"40000", b""]
        with self.assertRaisesRegex(SystemExit, "H100 busy"):
            launcher.main()
        self.spawn.assert_not_called()

    def test_occupied_port(self):
        self.query.side_effect = [b"76000", b"12\n13\n", b"LISTEN"]
        with self.assertRaisesRegex(SystemExit, "9031"):
            launcher.main()
        self.spawn.assert_not_called()

    def test_maintenance(self):
        self.relay.return_value = ({"backend": "a6000"}, "a6000")
        with self.assertRaisesRegex(SystemExit, "relay route"):
            launcher.main()
        self.spawn.assert_not_called()
