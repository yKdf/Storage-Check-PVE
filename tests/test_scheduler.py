from dataclasses import replace
import unittest

from proxmox_storage_dependencies.config import Settings, parse_settings
from proxmox_storage_dependencies.scheduler import BootQueue, Guest, Scheduler
from proxmox_storage_dependencies.storage import ProbeResult


def guest(vmid, order, *storages):
    return Guest(
        vmid, "qemu", f"vm-{vmid}", True, False, False, False, order, 3, "digest",
        {store: {f"{store}:vm-{vmid}-disk-0"} for store in storages}, None,
    )


class SettingsTests(unittest.TestCase):
    def test_defaults_and_node_overrides(self):
        settings = parse_settings({
            "global": {"guestDependencies": {"104": [101]}, "stableSeconds": 40},
            "nodes": {"pve-a": {"enabled": False, "guestDependencies": {}}},
        }, "pve-a")
        self.assertEqual(settings, Settings(enabled=False, stableSeconds=40))

    def test_reject_invalid_values_and_cycles(self):
        for invalid in (
            {"enabled": 1}, {"checkTimeout": 0}, {"intervalSeconds": True}, {"unknown": 5},
            {"nvmeIoQueues": -1}, {"nvmeIoQueues": 65536}, {"nvmeIoQueues": True},
            {"guestDependencies": {"104": [103], "103": [104]}},
            {"guestDependencies": {"104": [104]}},
            {"guestDependencies": {"104": [103, 103]}},
            {"guestDependencies": {"104": ["103"]}},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse_settings({"global": invalid}, "pve-a")

    def test_nvme_queue_count_can_be_inherited_overridden_or_disabled(self):
        config = {"global": {"nvmeIoQueues": 4}, "nodes": {"pve-a": {"nvmeIoQueues": 0}}}
        self.assertEqual(parse_settings(config, "pve-a").nvmeIoQueues, 0)
        self.assertEqual(parse_settings(config, "pve-b").nvmeIoQueues, 4)


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings()
        self.queue = BootQueue()
        self.scheduler = Scheduler(self.queue)
        self.inventory = {"local-lvm": {"remote": False}, "truenas": {"remote": True}}
        self.guests = {
            100: guest(100, 1, "truenas"),
            101: guest(101, 2, "local-lvm"),
            102: guest(102, 2, "truenas"),
            103: replace(guest(103, 2, "local-lvm"), onboot=False),
            104: guest(104, 3, "local-lvm", "truenas"),
        }
        self.queue.enroll(self.guests, 0)

    def apply_probes(self, now, statuses, failures=()):
        requests = self.scheduler.probe_requests(self.guests, self.inventory, True, True)
        self.scheduler.begin_observations(requests, ("digest", True, 5))
        results = {}
        for store, available in statuses.items():
            results[store] = ProbeResult(available, "available" if available else "offline", {
                volume: "missing volume" if volume in failures else None for volume in requests[store]
            })
        self.scheduler.observe({key: requests[key] for key in results}, self.inventory, results, now, 25)

    def states(self, now, *, quorate=True, tasks=None):
        return {
            vmid: self.scheduler.assess(vm, self.guests, tasks or {}, self.settings, now, 0, quorate)
            for vmid, vm in self.guests.items()
        }

    def choose(self, now, **kwargs):
        return self.scheduler.choose(self.guests, self.states(now, **kwargs), self.settings, now)

    def test_local_provider_starts_while_remote_probe_waits(self):
        self.apply_probes(1, {"local-lvm": True})
        self.assertEqual(self.choose(1).vmid, 101)
        self.assertIn("check in progress", self.states(1)[100][1])
        self.assertEqual(self.states(1)[103][0], "manual")
        self.queue.finish(101, "started")
        self.assertIsNone(self.choose(1))

    def test_example_truenas_recovery_respects_stability_and_order(self):
        self.apply_probes(1, {"local-lvm": True, "truenas": False})
        self.assertEqual(self.choose(1).vmid, 101)
        self.queue.finish(101, "started")
        for now in range(10, 70, 10):
            self.apply_probes(now, {"local-lvm": True, "truenas": True})
            self.assertIsNone(self.choose(now))
        self.assertIsNone(self.choose(70), "stability requires a successful sample spanning the interval")
        self.apply_probes(70, {"local-lvm": True, "truenas": True})
        for vmid in (100, 102, 104):
            self.assertEqual(self.choose(70).vmid, vmid)
            self.queue.finish(vmid, "started")

    def test_unreadable_volume_does_not_block_neighboring_volumes(self):
        self.settings = replace(self.settings, stableSeconds=0)
        self.apply_probes(1, {"local-lvm": True, "truenas": True}, {"truenas:vm-100-disk-0"})
        self.assertEqual(self.choose(1).vmid, 101)
        self.assertIn("missing volume", self.states(1)[100][1])
        self.assertEqual(self.states(1)[102][0], "ready")

    def test_quorum_prerequisite_and_native_task_arbitration(self):
        self.settings = replace(self.settings, stableSeconds=0, guestDependencies={104: (101,)})
        self.apply_probes(1, {"local-lvm": True, "truenas": True})
        self.assertIsNone(self.choose(1, quorate=False))
        self.assertIn("prerequisite guest 101", self.states(1)[104][1])
        self.guests[101] = replace(self.guests[101], running=True)
        self.assertEqual(self.states(1)[104][0], "ready")
        self.assertEqual(self.states(1, tasks={"100": [{"running": True}]})[100][0], "starting")

    def test_active_group_and_startup_delay(self):
        self.settings = replace(self.settings, stableSeconds=0, maxParallelStarts=2)
        self.apply_probes(1, {"local-lvm": True, "truenas": True})
        self.queue.flights["100"] = {"order": 1}
        self.assertIsNone(self.choose(1))
        self.queue.finish(100, "started")
        self.queue.next_start = 4
        self.assertIsNone(self.choose(3))
        self.assertEqual(self.choose(4).vmid, 101)

    def test_no_automatic_restart_after_run_and_no_late_enrollment(self):
        self.apply_probes(1, {"local-lvm": True, "truenas": False})
        self.queue.finish(101, "running")
        self.guests[105] = guest(105, 1, "local-lvm")
        self.queue.enroll(self.guests, 0)
        self.assertIsNone(self.choose(1))
        self.assertEqual(self.states(1)[101][0], "started")
        self.assertEqual(self.states(1)[105][0], "manual")

    def test_recovery_waits_after_local_failure_and_task_error_backs_off(self):
        self.apply_probes(1, {"local-lvm": False, "truenas": False})
        for now in range(10, 71, 10):
            self.apply_probes(now, {"local-lvm": True, "truenas": False})
        self.assertEqual(self.choose(70).vmid, 101)
        self.queue.fail(101, "guest is locked", 70)
        self.assertEqual(self.states(79)[101], ("retry", "guest is locked"))
        self.assertEqual(self.choose(80).vmid, 101)


if __name__ == "__main__":
    unittest.main()
