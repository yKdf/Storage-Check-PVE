"""Local boot daemon and persistence for native Proxmox start tasks."""

from contextlib import contextmanager
from dataclasses import asdict
import fcntl
import json
import logging
import math
import os
import signal
import subprocess
import tempfile
import time

from .config import BOOT_ID, RUNTIME, STATE, local_node, read_json, read_settings, write_json
from .nvme import apply_queues
from .scheduler import BootQueue, Guest, Scheduler, boot_time
from .storage import MAX_PARALLEL_PROBES, StorageProbes

HELPER = "/usr/lib/proxmox-storage-dependencies/pve-guests"
HISTORY_LIMIT = 250
NATIVE_TIMEOUT = 12
NVME_CHECK_INTERVAL = 10
LOGGER = logging.getLogger("proxmox-storage-dependencies")


class ShutdownRequested(BaseException):
    """Leave the event loop promptly so native guest shutdown can proceed."""


def stop_daemon(_signal, _frame):
    raise ShutdownRequested


@contextmanager
def lock(path, *, nonblocking=False):
    fd = os.open(path, os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    try:
        operation = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
        fcntl.flock(fd, operation)
        yield
    finally:
        os.close(fd)


def read_armed(node, boot_id):
    marker = read_json(RUNTIME / "armed.json", {})
    if marker.get("node") == node and marker.get("bootId") == boot_id:
        return marker["armedAt"]
    return None


def sync_nvme_queues(node, *, reset=False):
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock(RUNTIME / "nvme-queues.lock"):
        queues = 0 if reset else read_settings(node).nvmeIoQueues
        if apply_queues(queues):
            LOGGER.info("Applied NVMe-oF I/O queue setting (%s)", queues or "default")


def set_armed(armed):
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    node = local_node()
    boot_id = BOOT_ID.read_text().strip()
    with lock(RUNTIME / "dispatch.lock"):
        if armed:
            if read_armed(node, boot_id) is None:
                write_json(RUNTIME / "armed.json", {
                    "node": node, "bootId": boot_id, "armedAt": boot_time(),
                })
        else:
            (RUNTIME / "armed.json").unlink(missing_ok=True)


class Native:
    def __init__(self):
        self.pending = None

    def run(self, *arguments):
        if self.pending and self.pending.poll() is None:
            raise RuntimeError("Previous native command has not left the kernel")

        # Regular files let a foreground timeout return even if a forked worker still has a FD.
        # The native job redirects its own output to the regular Proxmox task log.
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            process = subprocess.Popen(
                [HELPER, *arguments], stdin=subprocess.DEVNULL, stdout=output, stderr=errors,
            )
            self.pending = process
            try:
                process.wait(timeout=NATIVE_TIMEOUT)
            except subprocess.TimeoutExpired as error:
                process.kill()
                raise RuntimeError("Native Proxmox command timed out") from error
            except ShutdownRequested:
                process.kill()
                raise
            errors.seek(0)
            diagnostic = errors.read(8192).decode("utf-8", errors="replace").strip()
            if process.returncode:
                raise RuntimeError(diagnostic or f"Native Proxmox command exited {process.returncode}")
            if diagnostic:
                LOGGER.debug("Native command: %s", diagnostic)
            output.seek(0)
            return json.load(output)


class Daemon:
    def __init__(self, probes):
        self.node = local_node()
        self.boot_id = BOOT_ID.read_text().strip()
        self.native = Native()
        self.probes = probes
        self.sweep = None
        self.next_probe = 0
        self.last_requests = {}
        self.snapshot = None
        self.next_snapshot = 0
        self.last_error = None
        self.last_storage_states = {}
        runtime_state = read_json(RUNTIME / "queue.json", {})
        if runtime_state.get("bootId") == self.boot_id and runtime_state.get("node") == self.node:
            self.queue = BootQueue(**runtime_state["queue"])
        else:
            self.queue = BootQueue()
        self.scheduler = Scheduler(self.queue)
        try:
            self.history = read_json(STATE / "history.json", [])[-HISTORY_LIMIT:]
        except (ValueError, TypeError, OSError) as error:
            LOGGER.warning("Unable to read event history: %s", error)
            self.history = []
        self.persisted_queue = asdict(self.queue)

    def save_queue(self):
        record = asdict(self.queue)
        if record != self.persisted_queue:
            write_json(RUNTIME / "queue.json", {
                "bootId": self.boot_id, "node": self.node, "queue": record,
            })
            self.persisted_queue = record

    def event(self, event, reason, vmid=None, kind=None, upid=None):
        writer = LOGGER.warning if event in {"error", "start-error", "storage-unavailable"} else LOGGER.info
        reason = str(reason).strip()[:1024]
        writer("%s%s: %s", event, f" guest {vmid}" if vmid else "", reason)
        self.history.append({
            "timestamp": int(time.time()), "vmid": vmid, "type": kind,
            "event": event, "reason": reason, "upid": upid,
        })
        self.history = self.history[-HISTORY_LIMIT:]
        try:
            write_json(STATE / "history.json", self.history, durable=True)
        except OSError as error:
            LOGGER.warning("Unable to write event history: %s", error)

    def reconcile(self, guests, tasks, now, armed_at):
        for key, flight in list(self.queue.flights.items()):
            vmid = int(key)
            guest = guests.get(vmid)
            upid = flight.get("upid")
            observations = tasks.get(key, [])
            if upid:
                task = next((task for task in observations if task["upid"] == upid), None)
            else:
                # The service may have exited after the API forked but before receiving its UPID.
                candidates = [task for task in observations
                              if task["upid"] not in flight["existingTasks"]
                              and task["timestamp"] >= flight["issuedAt"]]
                task = max(candidates, key=lambda item: item["timestamp"], default=None)
                if task:
                    upid = flight["upid"] = task["upid"]
            if task and task["running"]:
                continue
            if guest and guest.running:
                self.queue.finish(vmid, "started")
                self.event("started", "Proxmox reports the guest is running", vmid, flight["type"], upid)
            elif task and task["result"] and (
                task["result"] == "OK" or task["result"].startswith("WARNINGS: ")
            ):
                self.queue.finish(vmid, "started")
                self.event("started", task["result"], vmid, flight["type"], upid)
            elif task or now - flight["since"] >= NATIVE_TIMEOUT + 5:
                reason = (task or {}).get("result") or flight.get("error") or "Unable to confirm the start task"
                self.queue.fail(vmid, reason, now)
                self.event("start-error", reason, vmid, flight["type"], upid)

        if armed_at is not None:
            for guest in guests.values():
                if (guest.running and self.queue.member(guest) and str(guest.vmid) not in self.queue.finished
                        and str(guest.vmid) not in self.queue.flights):
                    self.queue.finish(guest.vmid, "running")

    def dispatch(self, settings, armed_at, snapshot, guest, now):
        with lock(RUNTIME / "dispatch.lock"):
            if read_armed(self.node, self.boot_id) != armed_at or read_settings(self.node) != settings:
                return
            key = str(guest.vmid)
            flight = {
                "type": guest.kind, "since": now, "issuedAt": int(time.time()), "order": guest.order,
                "existingTasks": [task["upid"] for task in snapshot["tasks"].get(key, [])],
            }
            self.queue.flights[key] = flight
            self.queue.next_start = now + guest.up
            self.save_queue()
            try:
                dependencies = settings.guestDependencies.get(guest.vmid, ())
                result = self.native.run(
                    "start", guest.kind, key, guest.digest, snapshot["storageDigest"],
                    *map(str, dependencies),
                )
                upid = result.get("upid")
                if upid:
                    flight["upid"] = upid
                    self.queue.next_start = boot_time() + guest.up
                    self.save_queue()
                    self.event("start-requested", "Proxmox accepted start task", guest.vmid, guest.kind, upid)
                elif result.get("running"):
                    self.queue.finish(guest.vmid, "running")
                    self.queue.next_start = now
                elif result.get("existing"):
                    self.queue.flights.pop(key)
                    self.queue.next_start = now
                else:
                    raise RuntimeError("Proxmox did not return a start task")
            except (OSError, RuntimeError, ValueError) as error:
                # Treat a missing reply as ambiguous until the active task list is checked again.
                flight["error"] = str(error)
                LOGGER.warning("Start outcome for guest %s is pending reconciliation: %s", key, error)
            self.save_queue()

    def publish(self, settings, armed_at, snapshot, guests, states, now, error=None):
        settings_effective = bool(settings and settings.enabled)
        status = {
            "node": self.node, "bootId": self.boot_id, "armed": armed_at is not None,
            "enabled": settings_effective, "quorate": snapshot.get("quorate"),
            "updatedAt": int(time.time()), "error": error, "storages": [], "guests": [],
        }
        if settings and not error:
            inventory = snapshot["storages"]
            for storage, observed in sorted(self.scheduler.storages.items()):
                observed_reason = observed.blocked(now, settings)
                storage_type = inventory.get(storage, {}).get("type", "path" if storage.startswith("@path:") else "unknown")
                status["storages"].append({
                    "id": storage, "type": storage_type, "available": observed.available,
                    "stable": not observed_reason, "reason": observed_reason or observed.reason,
                    "stableFor": observed.stable_for(now),
                })
            for guest in sorted(guests.values(), key=lambda vm: (vm.order, vm.vmid)):
                state, reason = states[guest.vmid]
                if state == "ready":
                    state, reason = "waiting", "Waiting for the next startup slot"
                age = self.queue.waiting_since.get(str(guest.vmid), now)
                waiting = int(max(0, now - age)) if state in {"waiting", "retry", "starting", "error"} else 0
                status["guests"].append({
                    "vmid": guest.vmid, "type": guest.kind, "name": guest.name,
                    "onboot": guest.onboot, "ha": guest.ha, "status": state, "reason": reason,
                    "waitingSeconds": waiting, "storages": sorted(guest.volumes),
                    "dependencies": settings.guestDependencies.get(guest.vmid, ()),
                    "volumes": {key: sorted(values) for key, values in guest.volumes.items()},
                })
        write_json(RUNTIME / "status.json", status)

    def tick(self, settings, armed_at):
        if boot_time() >= self.next_snapshot or self.snapshot is None:
            known = [flight["upid"] for flight in self.queue.flights.values() if flight.get("upid")]
            self.snapshot = self.native.run("snapshot", *known)
            if self.snapshot["node"] != self.node:
                raise RuntimeError("Proxmox inventory returned a different node")
            sample_interval = min(2, settings.intervalSeconds) if self.queue.flights else settings.intervalSeconds
            self.next_snapshot = boot_time() + sample_interval
        snapshot = self.snapshot
        guests = {guest.vmid: guest for guest in map(Guest.from_native, snapshot["guests"])}
        managed = settings.enabled and armed_at is not None
        if managed:
            self.queue.enroll(guests, armed_at)
        self.reconcile(guests, snapshot["tasks"], boot_time(), armed_at)
        self.save_queue()

        requests = self.scheduler.probe_requests(guests, snapshot["storages"], managed, settings.checkVolumes)
        self.check_storages(settings, requests, snapshot)

        now = boot_time()
        states = {
            guest.vmid: self.scheduler.assess(
                guest, guests, snapshot["tasks"], settings, now, armed_at, snapshot["quorate"],
            ) for guest in guests.values()
        }
        ready = self.scheduler.choose(guests, states, settings, now)
        if ready:
            self.dispatch(settings, armed_at, snapshot, ready, now)
            self.next_snapshot = min(self.next_snapshot, boot_time() + 1)
            states[ready.vmid] = self.scheduler.assess(
                ready, guests, snapshot["tasks"], settings, boot_time(), armed_at, snapshot["quorate"],
            )
        self.publish(settings, armed_at, snapshot, guests, states, boot_time())
        self.last_error = None
        if self.sweep:
            return 0.25
        if self.queue.flights or ready:
            return min(1, settings.intervalSeconds)
        delay_until_start = self.queue.next_start - boot_time()
        if delay_until_start > 0:
            return min(settings.intervalSeconds, delay_until_start)
        return max(0.2, min(settings.intervalSeconds, self.next_probe - boot_time()))

    def check_storages(self, settings, requests, snapshot):
        identity = snapshot["storageDigest"], settings.checkVolumes, settings.checkTimeout
        changed = self.scheduler.probe_identity != identity
        if self.sweep and changed:
            self.sweep.cancel()
            self.sweep = None
        added = any(
            key not in self.last_requests or values - self.last_requests[key] for key, values in requests.items()
        )
        now = boot_time()
        if self.sweep is None and (now >= self.next_probe or changed or added):
            self.scheduler.begin_observations(requests, identity)
            self.sweep = self.probes.start_refresh(requests, settings.checkTimeout, settings.checkVolumes)
            self.last_requests = requests
        if self.sweep is None:
            return

        results = self.sweep.poll()
        now = boot_time()
        completed = set(results)
        if self.sweep.done:
            # A missing result must fail closed and clear any previously available observation.
            completed.update(self.scheduler.probing)
            self.sweep = None
            self.next_probe = now + settings.intervalSeconds
        expected_waves = max(1, math.ceil(len(self.last_requests) / MAX_PARALLEL_PROBES))
        gap = settings.intervalSeconds + 2 * expected_waves * (settings.checkTimeout + 1) + 2
        self.scheduler.observe(
            {storage: self.last_requests[storage] for storage in completed},
            snapshot["storages"], results, now, gap, now - time.monotonic(),
        )
        for storage in completed:
            observation = self.scheduler.storages[storage]
            previous = self.last_storage_states.get(storage)
            if previous != observation.available and (previous is not None or not observation.available):
                event = "storage-available" if observation.available else "storage-unavailable"
                self.event(event, f"{storage}: {observation.reason}")
            self.last_storage_states[storage] = observation.available

    def run(self):
        nvme_error = None
        last_nvme_queues = None
        next_nvme_check = 0
        try:
            while True:
                settings = armed_at = None
                try:
                    armed_at = read_armed(self.node, self.boot_id)
                    settings = read_settings(self.node)
                    now = time.monotonic()
                    if settings.nvmeIoQueues != last_nvme_queues or now >= next_nvme_check:
                        last_nvme_queues = settings.nvmeIoQueues
                        next_nvme_check = now + NVME_CHECK_INTERVAL
                        try:
                            sync_nvme_queues(self.node)
                            nvme_error = None
                        except (OSError, ValueError) as error:
                            if str(error) != nvme_error:
                                nvme_error = str(error)
                                LOGGER.warning("Could not apply NVMe-oF I/O queue setting: %s", error)
                    delay = self.tick(settings, armed_at)
                except (KeyError, TypeError, ValueError, OSError, RuntimeError) as error:
                    message = str(error)[:1024]
                    if message != self.last_error:
                        self.event("error", message)
                        self.last_error = message
                    self.publish(settings, armed_at, {}, {}, {}, boot_time(), error=message)
                    delay = settings.intervalSeconds if settings else 5
                time.sleep(delay)
        finally:
            if self.sweep:
                self.sweep.cancel()


def run_daemon():
    RUNTIME.mkdir(mode=0o700, parents=True, exist_ok=True)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    signal.signal(signal.SIGTERM, stop_daemon)
    signal.signal(signal.SIGINT, stop_daemon)
    try:
        with lock(RUNTIME / "daemon.lock", nonblocking=True):
            Daemon(StorageProbes()).run()
    except ShutdownRequested:
        LOGGER.info("Boot scheduler stopped")
