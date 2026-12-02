import json
import subprocess
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from threading import Barrier, Event
from time import monotonic, sleep
from unittest.mock import patch

from proxmox_storage_dependencies.storage import PROBE_SLICE, StorageProbes


class StorageProbeTests(unittest.TestCase):
    def setUp(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.root = Path(tempdir.name)
        self.controllers = self.root / "cgroup.controllers"
        self.controllers.touch()
        self.helper = Path("pve-storage")
        self.probes = StorageProbes(self.helper, cgroup_root=self.root)

    def completed(self, *, volumes=None, remote=None):
        stdout = json.dumps({"available": True, "reason": "", "volumes": volumes or {}, "remote": remote})
        return subprocess.CompletedProcess([], 0, stdout=stdout.encode(), stderr=b"")

    def collect(self, sweep, *, count=None):
        results = {}
        deadline = monotonic() + 2
        while not sweep.done and (count is None or len(results) < count) and monotonic() < deadline:
            results.update(sweep.poll())
            if not sweep.done:
                sleep(0.01)
        self.assertTrue(sweep.done or (count is not None and len(results) >= count))
        return results

    def refresh(self, requests, check_volumes=True, probes=None):
        sweep = (probes or self.probes).start_refresh(requests, 5, check_volumes)
        self.addCleanup(sweep.cancel)
        return self.collect(sweep)

    @patch("proxmox_storage_dependencies.storage._run_probe")
    def test_requires_cgroup_v2(self, run):
        self.controllers.unlink()
        result = self.refresh({"nfs": set()})
        self.assertFalse(result["nfs"].available)
        self.assertIn("cgroup v2", result["nfs"].reason)
        run.assert_not_called()

    @patch("proxmox_storage_dependencies.storage._run_probe")
    def test_lingering_processes_prevent_relaunch_across_instances(self, run):
        unit = "psd-probe-" + sha256(b"nfs").hexdigest() + ".service"
        events = self.root / PROBE_SLICE / unit / "cgroup.events"
        events.parent.mkdir(parents=True)
        events.write_text("populated 1\nfrozen 0\n", encoding="ascii")

        result = self.refresh({"nfs": set()})
        second = self.refresh({"nfs": set()}, probes=StorageProbes(self.helper, cgroup_root=self.root))
        self.assertFalse(result["nfs"].available)
        self.assertFalse(second["nfs"].available)
        run.assert_not_called()

        events.write_text("populated 0\nfrozen 0\n", encoding="ascii")
        run.return_value = self.completed()
        self.assertTrue(self.refresh({"nfs": set()})["nfs"].available)
        run.assert_called_once()

    @patch("proxmox_storage_dependencies.storage._run_probe")
    def test_isolation_lets_other_storages_finish_during_timeout(self, run):
        both_started = Barrier(2, timeout=2)
        release_nfs = Event()
        self.addCleanup(release_nfs.set)

        def inspect(command, request, timeout, cancelled):
            self.assertIn("--property=ExitType=cgroup", command)
            self.assertIn("--property=RuntimeMaxSec=5s", command)
            self.assertEqual(timeout, 5.5)
            both_started.wait()
            if request["storage"] == "nfs":
                release_nfs.wait(2)
                raise subprocess.TimeoutExpired(command, timeout)
            return self.completed(volumes={"lvm:vm-101-disk-0": None})

        run.side_effect = inspect
        sweep = self.probes.start_refresh({"nfs": set(), "lvm": {"lvm:vm-101-disk-0"}}, 5, True)
        self.addCleanup(sweep.cancel)
        result = self.collect(sweep, count=1)
        self.assertEqual(set(result), {"lvm"})
        self.assertTrue(result["lvm"].available)
        self.assertIsNone(result["lvm"].volumes["lvm:vm-101-disk-0"])
        self.assertIsNotNone(result["lvm"].checked_at)
        self.assertFalse(sweep.done)
        release_nfs.set()
        result = self.collect(sweep)
        self.assertFalse(result["nfs"].available)
        self.assertIn("timed out", result["nfs"].reason)

    @patch("proxmox_storage_dependencies.storage._run_probe")
    def test_requires_explicit_volume_result_and_honors_setting(self, run):
        run.return_value = self.completed(volumes={"nfs:missing": "volume is missing"}, remote=True)
        requests = {"nfs": {"nfs:missing", "nfs:unreported"}}
        result = self.refresh(requests)["nfs"]
        self.assertTrue(result.available)
        self.assertTrue(result.remote)
        self.assertEqual(result.volumes["nfs:missing"], "volume is missing")
        self.assertIn("did not validate", result.volumes["nfs:unreported"])
        self.refresh(requests, check_volumes=False)
        request = run.call_args.args[1]
        self.assertEqual(request["volumes"], [])
        self.assertFalse(request["checkVolumes"])

    @patch("proxmox_storage_dependencies.storage._run_probe")
    def test_malformed_helper_response_fails_closed(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, stdout=b'{"available":"true"}', stderr=b"")
        result = self.refresh({"nfs": set()})["nfs"]
        self.assertFalse(result.available)
        self.assertIn("invalid response", result.reason)


if __name__ == "__main__":
    unittest.main()
