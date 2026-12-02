import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from proxmox_storage_dependencies import daemon
from proxmox_storage_dependencies.config import Settings
from proxmox_storage_dependencies.storage import ProbeResult


VM = {
    "vmid": 101, "type": "qemu", "name": "truenas", "onboot": True, "ha": False,
    "template": False, "running": False, "order": 1, "up": 3, "digest": "guest-digest",
    "volumes": {"local-lvm": ["local-lvm:vm-101-disk-0"]},
}


class DaemonTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.runtime = root / "run"
        self.runtime.mkdir()
        self.state = root / "state"
        self.state.mkdir()
        boot_id_path = root / "boot_id"
        boot_id_path.write_text("test-boot\n")
        self.settings = Settings()
        self.clock = 1.0
        stack = patch.multiple(daemon, RUNTIME=self.runtime, STATE=self.state, BOOT_ID=boot_id_path)
        self.addCleanup(stack.stop)
        stack.start()
        for name, value in {
            "local_node": lambda: "pve-a",
            "boot_time": lambda: self.clock,
            "read_settings": lambda _: self.settings,
        }.items():
            substitute = patch.object(daemon, name, value)
            self.addCleanup(substitute.stop)
            substitute.start()
        daemon.set_armed(True)
        self.sweep = Mock(done=False)
        self.sweep.poll.side_effect = [
            {"local-lvm": ProbeResult(True, "available", {"local-lvm:vm-101-disk-0": None})}, {},
        ]
        self.probes = Mock()
        self.probes.start_refresh.return_value = self.sweep

    def snapshot(self, tasks=None):
        return {
            "node": "pve-a", "quorate": True, "storageDigest": "storage-digest",
            "storages": {"local-lvm": {"type": "lvmthin", "remote": False}, "nfs": {"type": "nfs", "remote": True}},
            "guests": [VM], "tasks": tasks or {},
        }

    def test_dispatch_while_other_storage_still_probing_and_reconcile_restart(self):
        armed_at = daemon.read_armed("pve-a", "test-boot")
        first = daemon.Daemon(self.probes)
        first.native.run = Mock(side_effect=[self.snapshot(), {"upid": "task-101"}])
        self.assertEqual(first.tick(self.settings, armed_at), 0.25)
        first.native.run.assert_called_with("start", "qemu", "101", "guest-digest", "storage-digest")
        status = json.loads((self.runtime / "status.json").read_text())
        self.assertEqual(status["guests"][0]["status"], "starting")

        self.clock = 5.0
        restarted = daemon.Daemon(self.probes)
        restarted.native.run = Mock(return_value=self.snapshot({
            "101": [{"upid": "task-101", "running": False, "result": "OK"}],
        }))
        restarted.tick(self.settings, armed_at)
        restarted.native.run.assert_called_once_with("snapshot", "task-101")
        self.assertEqual(restarted.queue.finished["101"], "started")
        status = json.loads((self.runtime / "status.json").read_text())
        self.assertEqual(status["guests"][0]["status"], "started")
        history = json.loads((self.state / "history.json").read_text())
        self.assertEqual([event["event"] for event in history], ["start-requested", "started"])

    def test_disabled_boot_does_not_enroll(self):
        daemon.set_armed(False)
        self.sweep.poll.side_effect = None
        self.sweep.poll.return_value = {}
        service = daemon.Daemon(self.probes)
        service.native.run = Mock(return_value=self.snapshot())
        service.tick(self.settings, None)
        service.native.run.assert_called_once_with("snapshot")
        self.assertIsNone(service.queue.members)


if __name__ == "__main__":
    unittest.main()
