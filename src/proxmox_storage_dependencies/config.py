"""Settings shared through pmxcfs and private node-local state files."""

from collections import deque
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import tempfile

CONFIG = Path("/etc/pve/priv/proxmox-storage-dependencies.json")
RUNTIME = Path("/run/proxmox-storage-dependencies")
STATE = Path("/var/lib/proxmox-storage-dependencies")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
NODE_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*\Z")
GUEST_PATTERN = re.compile(r"[1-9][0-9]{2,8}\Z")


@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    stableSeconds: int = 60
    intervalSeconds: int = 10
    checkTimeout: int = 5
    checkVolumes: bool = True
    requireQuorum: bool = True
    startupDelay: int = 0
    maxParallelStarts: int = 1
    nvmeIoQueues: int = 0
    guestDependencies: dict[int, tuple[int, ...]] = field(default_factory=dict)


BOOLEANS = {"enabled", "checkVolumes", "requireQuorum"}
RANGES = {
    "stableSeconds": (0, 86400),
    "intervalSeconds": (1, 3600),
    "checkTimeout": (1, 120),
    "startupDelay": (0, 86400),
    "maxParallelStarts": (1, 64),
    "nvmeIoQueues": (0, 65535),
}


def parse_dependencies(value):
    if not isinstance(value, dict):
        raise ValueError("guestDependencies must be an object keyed by VMID")
    graph = {}
    for guest, requirements in value.items():
        if not GUEST_PATTERN.fullmatch(guest) or not isinstance(requirements, list):
            raise ValueError(f"invalid guestDependencies entry for {guest}")
        if any(type(dep) is not int or not 100 <= dep <= 999999999 for dep in requirements):
            raise ValueError(f"invalid prerequisite VMID for {guest}")
        if len(set(requirements)) != len(requirements) or int(guest) in requirements:
            raise ValueError(f"duplicate or self dependency for {guest}")
        graph[int(guest)] = tuple(requirements)

    # Iterative topological check also handles long chains without recursion.
    incoming = {guest: 0 for guest in graph}
    dependents = {guest: [] for guest in graph}
    for guest, requirements in graph.items():
        for dependency in requirements:
            if dependency in graph:
                incoming[guest] += 1
                dependents[dependency].append(guest)
    ready = deque(guest for guest, count in incoming.items() if not count)
    visited = 0
    while ready:
        visited += 1
        for dependent in dependents[ready.popleft()]:
            incoming[dependent] -= 1
            if incoming[dependent] == 0:
                ready.append(dependent)
    if visited != len(graph):
        raise ValueError("guestDependencies contains a cycle")
    return graph


def parse_section(section):
    if not isinstance(section, dict):
        raise ValueError("settings section must be an object")
    validated = {}
    for key, value in section.items():
        if key in BOOLEANS:
            if type(value) is not bool:
                raise ValueError(f"{key} must be a boolean")
        elif key in RANGES:
            minimum, maximum = RANGES[key]
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"{key} must be an integer between {minimum} and {maximum}")
        elif key == "guestDependencies":
            value = parse_dependencies(value)
        else:
            raise ValueError(f"unknown setting {key}")
        validated[key] = value
    return validated


def parse_settings(document, node):
    if not isinstance(document, dict) or set(document) - {"global", "nodes"}:
        raise ValueError("configuration must contain only global and nodes sections")
    global_settings = parse_section(document.get("global", {}))
    nodes = document.get("nodes", {})
    if not isinstance(nodes, dict):
        raise ValueError("nodes must be an object")
    overrides = {}
    for name, section in nodes.items():
        if not NODE_PATTERN.fullmatch(name):
            raise ValueError(f"invalid node name {name}")
        parsed = parse_section(section)
        if name == node:
            overrides = parsed
    return Settings(**(global_settings | overrides))


def local_node():
    # PVE::INotify::nodename uses the first component of uname's nodename.
    return os.uname().nodename.split(".", 1)[0]


def read_settings(node):
    if not (CONFIG.parent.parent / "local").is_symlink():
        raise OSError("pmxcfs is unavailable")
    return parse_settings(read_json(CONFIG, {}), node)


def read_json(path, default):
    try:
        with path.open(encoding="utf-8") as source:
            return json.load(source)
    except FileNotFoundError:
        return default


def write_json(path, value, *, durable=False):
    # Readers see the previous complete revision until the replacement is ready.
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=f".{path.name}.", delete=False, mode="w", encoding="utf-8"
    ) as output:
        temporary = Path(output.name)
        try:
            json.dump(value, output, ensure_ascii=True, separators=(",", ":"))
            output.write("\n")
            if durable:
                output.flush()
                os.fsync(output.fileno())
            output.close()
            temporary.replace(path)
            if durable:
                directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)
