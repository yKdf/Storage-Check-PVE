"""Run each Proxmox storage check in its own bounded systemd cgroup."""

import json
import logging
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryFile
from threading import Event
from time import monotonic


PROBE_HELPER = Path("/usr/lib/proxmox-storage-dependencies/pve-storage")
PROBE_SLICE = "proxmoxstorageprobes.slice"
CGROUP_ROOT = Path("/sys/fs/cgroup")
MAX_PARALLEL_PROBES = 16
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProbeResult:
    available: bool
    reason: str = ""
    volumes: dict[str, str | None] = field(default_factory=dict)
    remote: bool | None = None
    checked_at: float | None = None


class ProbeSweep:
    def __init__(self, probe, dependencies, timeout, check_volumes):
        self._cancelled = Event()
        self._pool = None
        self._pending = {}
        if dependencies:
            self._pool = ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_PROBES, len(dependencies)))
            self._pending = {
                storage: self._pool.submit(probe, storage, volumes, timeout, check_volumes, self._cancelled)
                for storage, volumes in dependencies.items()
            }

    @property
    def done(self) -> bool:
        return not self._pending

    def poll(self) -> dict[str, ProbeResult]:
        completed = {storage: future for storage, future in self._pending.items() if future.done()}
        for storage in completed:
            del self._pending[storage]
        if self.done and self._pool is not None:
            self._pool.shutdown(wait=False)
            self._pool = None
        return {storage: future.result() for storage, future in completed.items()}

    def cancel(self) -> None:
        self._cancelled.set()
        self._pending.clear()
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None


def _run_probe(command, request, timeout, cancelled):
    deadline = monotonic() + timeout
    if cancelled.is_set():
        raise InterruptedError("storage probe cancelled")
    with TemporaryFile() as request_file:
        request_file.write(json.dumps(request, ensure_ascii=False).encode("utf-8"))
        request_file.seek(0)
        with subprocess.Popen(command, stdin=request_file, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as client:
            try:
                while not cancelled.is_set():
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(command, timeout)
                    try:
                        stdout, _ = client.communicate(timeout=min(remaining, 0.25))
                    except subprocess.TimeoutExpired:
                        continue
                    return subprocess.CompletedProcess(command, client.returncode, stdout=stdout)
                raise InterruptedError("storage probe cancelled")
            except BaseException:
                # Kill the D-Bus client only. The manager stops the isolated cgroup even if
                # an uninterruptible descendant keeps the inherited output descriptor open.
                client.kill()
                raise


class StorageProbes:
    def __init__(self, helper: Path = PROBE_HELPER, cgroup_root: Path = CGROUP_ROOT):
        self.helper = helper
        self.cgroup_root = cgroup_root

    def start_refresh(
        self, dependencies: dict[str, set[str]], timeout: float, check_volumes: bool
    ) -> ProbeSweep:
        return ProbeSweep(self._measure, dependencies, timeout, check_volumes)

    def _measure(self, storage, volumes, timeout, check_volumes, cancelled):
        if not (self.cgroup_root / "cgroup.controllers").exists():
            return ProbeResult(False, "cgroup v2 is required to isolate storage probes", checked_at=monotonic())
        result = self._probe(storage, volumes, timeout, check_volumes, cancelled)
        return replace(result, checked_at=monotonic())

    def _probe(
        self, storage: str, volumes: set[str], timeout: float, check_volumes: bool, cancelled: Event
    ) -> ProbeResult:
        unit = "psd-probe-" + sha256(storage.encode("utf-8")).hexdigest() + ".service"
        events = self.cgroup_root / PROBE_SLICE / unit / "cgroup.events"
        try:
            try:
                populated = "populated 1" in events.read_text(encoding="ascii").splitlines()
            except FileNotFoundError:
                populated = False
            if populated:
                return ProbeResult(False, "previous storage probe still has processes in its cgroup")

            request = {
                "storage": storage,
                "volumes": sorted(volumes) if check_volumes else [],
                "timeout": timeout,
                "checkVolumes": check_volumes,
            }
            completed = _run_probe(
                [
                    "/usr/bin/systemd-run",
                    "--quiet",
                    "--pipe",
                    "--wait",
                    "--collect",
                    "--service-type=exec",
                    f"--unit={unit}",
                    f"--slice={PROBE_SLICE}",
                    "--property=ExitType=cgroup",
                    "--property=KillMode=control-group",
                    "--property=KillSignal=SIGKILL",
                    "--property=TimeoutStopSec=1s",
                    "--property=TasksMax=64",
                    f"--property=TimeoutStartSec={timeout:g}s",
                    f"--property=RuntimeMaxSec={timeout:g}s",
                    "--",
                    str(self.helper),
                ],
                request,
                # The client itself must never wait for a kernel I/O wait to finish.
                timeout + 0.5,
                cancelled,
            )
        except subprocess.TimeoutExpired:
            return ProbeResult(False, f"storage probe timed out after {timeout:g} seconds")
        except OSError as error:
            return ProbeResult(False, f"cannot run storage probe: {error.strerror or error}")

        if completed.returncode:
            # stderr from native commands can contain backend-specific connection details.
            LOG.debug("Storage probe %s exited with status %s", storage, completed.returncode)
            return ProbeResult(False, f"isolated storage probe exited with status {completed.returncode}")

        try:
            answer = json.loads(completed.stdout)
            result = answer["volumes"]
            if (
                type(answer["available"]) is not bool
                or not isinstance(answer["reason"], str)
                or not isinstance(result, dict)
                or any(value is not None and not isinstance(value, str) for value in result.values())
                or (answer.get("remote") is not None and type(answer["remote"]) is not bool)
            ):
                raise ValueError("expected a valid probe response")
        except (KeyError, TypeError, ValueError):
            return ProbeResult(False, "native storage helper returned an invalid response")

        if answer["available"] and check_volumes:
            for volume in volumes - result.keys():
                result[volume] = "native storage helper did not validate this volume"
        return ProbeResult(answer["available"], answer["reason"], result, answer.get("remote"))
