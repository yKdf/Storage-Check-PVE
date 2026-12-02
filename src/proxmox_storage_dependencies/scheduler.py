"""Evaluate storage and guest dependencies and track the boot queue."""

from dataclasses import dataclass, field
import time


@dataclass(frozen=True)
class Guest:
    vmid: int
    kind: str
    name: str
    onboot: bool
    ha: bool
    template: bool
    running: bool
    order: int
    up: int
    digest: str | None
    volumes: dict[str, set[str]]
    error: str | None

    @classmethod
    def from_native(cls, entry):
        return cls(
            entry["vmid"], entry["type"], entry["name"], entry["onboot"],
            entry["ha"], entry["template"], entry["running"], entry["order"],
            entry["up"], entry["digest"],
            {store: set(volumes) for store, volumes in entry["volumes"].items()},
            entry.get("error"),
        )


@dataclass
class Observation:
    available: bool = False
    reason: str = "Waiting for a storage check"
    since: float | None = None
    last_check: float | None = None
    needs_stability: bool = False
    max_age: float = 0

    def update(self, available, reason, remote, now, gap):
        if not available or (self.last_check is not None and now - self.last_check > gap):
            self.needs_stability = True
            self.since = None
        if available and self.since is None:
            self.since = now
        self.available = available
        self.reason = reason
        self.last_check = now
        self.max_age = gap
        self.needs_stability |= remote

    def stable_for(self, now):
        return int(max(0, now - self.since)) if self.since is not None else 0

    def blocked(self, now, settings):
        if not self.available:
            return self.reason
        if now - self.last_check > self.max_age:
            return "Latest storage check is stale"
        if self.needs_stability and self.last_check - self.since < settings.stableSeconds:
            return f"Stable for {self.stable_for(self.last_check)}/{settings.stableSeconds} seconds"
        return None


@dataclass
class BootQueue:
    # These records survive service restarts, even if a guest is manually stopped later.
    members: dict[str, str] | None = None
    finished: dict[str, str] = field(default_factory=dict)
    flights: dict[str, dict] = field(default_factory=dict)
    failures: dict[str, dict] = field(default_factory=dict)
    waiting_since: dict[str, float] = field(default_factory=dict)
    next_start: float = 0

    def enroll(self, guests, armed_at):
        if self.members is None:
            self.members = {
                str(vm.vmid): vm.kind for vm in guests.values()
                if vm.onboot and not vm.template and not vm.ha
            }
            self.waiting_since = dict.fromkeys(self.members, armed_at)

    def member(self, guest):
        return (self.members or {}).get(str(guest.vmid)) == guest.kind

    def finish(self, vmid, status):
        key = str(vmid)
        self.finished[key] = status
        self.flights.pop(key, None)
        self.failures.pop(key, None)

    def fail(self, vmid, reason, now):
        key = str(vmid)
        attempts = self.failures.get(key, {}).get("attempts", 0) + 1
        retry_after = min(300, 10 * 2 ** min(5, attempts - 1))
        self.failures[key] = {"attempts": attempts, "reason": reason, "retryAt": now + retry_after}
        self.flights.pop(key, None)


class Scheduler:
    def __init__(self, queue):
        self.queue = queue
        self.storages = {}
        self.volumes = {}
        self.probe_identity = None
        self.probing = set()

    def probe_requests(self, guests, inventory, managed, check_volumes):
        """Place storages used by pending boot guests ahead of monitoring-only checks."""
        requests = {}
        if managed:
            for guest in sorted(guests.values(), key=lambda vm: (vm.order, vm.vmid)):
                if (guest.running or not guest.onboot or guest.ha or guest.template or guest.error
                        or not self.queue.member(guest) or str(guest.vmid) in self.queue.finished):
                    continue
                for store, volumes in guest.volumes.items():
                    target = requests.setdefault(store, set())
                    if check_volumes:
                        target.update(volumes)
        requests = dict(sorted(
            requests.items(),
            key=lambda item: inventory.get(item[0], {}).get("remote", not item[0].startswith("@path:")),
        ))
        for store in inventory:
            requests.setdefault(store, set())
        return requests

    def begin_observations(self, requests, identity):
        if identity != self.probe_identity:
            self.storages.clear()
            self.volumes.clear()
        self.probe_identity = identity
        self.storages = {key: self.storages.get(key, Observation()) for key in requests}
        self.volumes = {
            key: value for key, value in self.volumes.items() if key[1] in requests.get(key[0], ())
        }
        self.probing = set(requests)

    def observe(self, requests, inventory, results, now, gap, clock_offset=0):
        for storage, volumes in requests.items():
            result = results.get(storage)
            available = bool(result and result.available)
            reason = result.reason if result else "Storage check did not return a result"
            remote = inventory.get(storage, {}).get("remote", not storage.startswith("@path:"))
            checked_at = getattr(result, "checked_at", None)
            if checked_at is None:
                checked_at = now
            else:
                checked_at += clock_offset
            if getattr(result, "remote", None) is not None:
                remote = result.remote
            self.storages[storage].update(available, reason, remote, checked_at, gap)
            for volume in volumes:
                if available:
                    volume_error = result.volumes.get(volume, "Volume check did not return a result")
                else:
                    volume_error = reason
                key = storage, volume
                observation = self.volumes.setdefault(key, Observation())
                observation.update(not volume_error, volume_error or "Available", remote, checked_at, gap)
        self.probing.difference_update(requests)

    def storage_blocker(self, guest, settings, now):
        for storage, volumes in sorted(guest.volumes.items()):
            if storage in self.probing:
                return f"{storage}: Storage check in progress"
            storage_problem = self.storages.get(storage, Observation()).blocked(now, settings)
            if storage_problem:
                return f"{storage}: {storage_problem}"
            if settings.checkVolumes:
                for volume in sorted(volumes):
                    problem = self.volumes.get((storage, volume), Observation()).blocked(now, settings)
                    if problem:
                        return f"{volume}: {problem}"
        return None

    def assess(self, guest, guests, tasks, settings, now, armed_at, quorate):
        key = str(guest.vmid)
        if key in self.queue.flights:
            return "starting", "Proxmox start task is in progress"
        if guest.error:
            return "error", guest.error
        if guest.template:
            return "template", "Guest is a template"
        if guest.ha:
            return "ha", "Guest is managed by Proxmox HA"
        if guest.running:
            return "running", "Guest is running"
        if not guest.onboot:
            return "manual", "Start at boot is disabled"
        if not settings.enabled or armed_at is None:
            return "disabled", "Storage-aware autostart is inactive for this boot"
        if not self.queue.member(guest):
            return "manual", "Guest was not enrolled in this boot queue"
        if key in self.queue.finished:
            return "started", "Guest was already handled during this boot"
        if any(task["running"] for task in tasks.get(key, [])):
            return "starting", "Proxmox already has a start task for this guest"
        if settings.requireQuorum and not quorate:
            return "waiting", "Waiting for cluster quorum"
        if now < armed_at + settings.startupDelay:
            return "waiting", "Waiting for the configured node startup delay"
        for vmid in settings.guestDependencies.get(guest.vmid, ()):
            dependency = guests.get(vmid)
            if dependency is None:
                return "waiting", f"Prerequisite guest {vmid} is not on this node"
            if not dependency.running or str(vmid) in self.queue.flights:
                return "waiting", f"Waiting for prerequisite guest {vmid} to run"
        storage_problem = self.storage_blocker(guest, settings, now)
        if storage_problem:
            return "waiting", storage_problem
        failure = self.queue.failures.get(key)
        if failure and now < failure["retryAt"]:
            return "retry", failure["reason"]
        return "ready", "Ready to start"

    def choose(self, guests, states, settings, now):
        active = self.queue.flights.values()
        if len(active) >= settings.maxParallelStarts or now < self.queue.next_start:
            return None
        active_order = min((flight["order"] for flight in active), default=None)
        eligible = (
            guest for guest in guests.values()
            if states[guest.vmid][0] == "ready"
            and (active_order is None or guest.order <= active_order)
        )
        return min(eligible, key=lambda guest: (guest.order, guest.vmid), default=None)


def boot_time():
    # CLOCK_BOOTTIME is retained across process restarts and counts suspend time.
    return time.clock_gettime(time.CLOCK_BOOTTIME)
