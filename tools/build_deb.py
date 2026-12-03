#!/usr/bin/env python3
"""Build a root-owned Debian binary package with only the Python standard library."""

import argparse
import gzip
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import tarfile


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "proxmox-storage-dependencies"
PRIVATE = f"usr/lib/{PACKAGE}"
SHARE = f"usr/share/{PACKAGE}"
DOC = f"usr/share/doc/{PACKAGE}"
UNIT = "usr/lib/systemd/system"
PERL = "usr/share/perl5/PVE/StorageDependencies"
EPOCH = int(os.environ.get("SOURCE_DATE_EPOCH", "0"))


def source(path):
    data = (ROOT / path).read_bytes()
    # Git sets LF, and this also supports a tree copied by a Windows editor.
    return data.replace(b"\r\n", b"\n")


def payload():
    files = {
        f"{PRIVATE}/boot": ("libexec/boot", 0o755),
        f"{PRIVATE}/integrate-boot": ("libexec/integrate-boot", 0o755),
        f"{PRIVATE}/integrate-web": ("web/integrate.py", 0o755),
        f"{PRIVATE}/pve-guests": ("libexec/pve-guests", 0o755),
        f"{PRIVATE}/pve-storage": ("libexec/pve-storage", 0o755),
        f"{PERL}/API.pm": ("lib/PVE/StorageDependencies/API.pm", 0o644),
        f"{PERL}/Volumes.pm": ("lib/PVE/StorageDependencies/Volumes.pm", 0o644),
        "usr/share/pve-manager/js/storage-dependencies.js": ("web/storage-dependencies.js", 0o644),
        f"{SHARE}/pve-guests.conf": ("systemd/pve-guests.conf", 0o644),
        f"{UNIT}/{PACKAGE}.service": (f"systemd/{PACKAGE}.service", 0o644),
        f"{UNIT}/proxmoxstorageprobes.slice": ("systemd/proxmoxstorageprobes.slice", 0o644),
        f"usr/lib/tmpfiles.d/{PACKAGE}.conf": (f"systemd/{PACKAGE}.tmpfiles", 0o644),
        f"{DOC}/README.md": ("README.md", 0o644),
        f"{DOC}/docs/architecture.md": ("docs/architecture.md", 0o644),
        f"{DOC}/docs/apt-repository.md": ("docs/apt-repository.md", 0o644),
        f"{DOC}/config.example.json": ("config.example.json", 0o644),
        f"{DOC}/copyright": ("debian/copyright", 0o644),
        f"{DOC}/LICENSE": ("LICENSE", 0o644),
    }
    module = "proxmox_storage_dependencies"
    module_dir = ROOT / "src" / module
    if not (module_dir / "__main__.py").is_file():
        raise ValueError("scheduler entry point is missing")
    for path in sorted(module_dir.glob("*.py")):
        files[f"{PRIVATE}/{module}/{path.name}"] = (path.relative_to(ROOT), 0o644)
    return {name: (source(path), mode) for name, (path, mode) in files.items()}


def tarball(files):
    archive = io.BytesIO()
    directories = {str(p) for name in files for p in PurePosixPath(name).parents}
    with tarfile.open(fileobj=archive, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name in sorted(directories, key=lambda x: (x.count("/"), x)):
            info = tarfile.TarInfo("./" + name if name != "." else ".")
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            info.mtime = EPOCH
            tar.addfile(info)
        for name, (data, mode) in sorted(files.items()):
            info = tarfile.TarInfo("./" + name)
            info.size = len(data)
            info.mode = mode
            info.mtime = EPOCH
            tar.addfile(info, io.BytesIO(data))
    return gzip.compress(archive.getvalue(), mtime=EPOCH)


def ar_member(stream, name, data):
    # Debian packages use the portable ar format with short member names.
    header = f"{name + '/':16}{EPOCH:<12}{0:<6}{0:<6}{'100644':8}{len(data):<10}`\n"
    stream.write(header.encode("ascii"))
    stream.write(data)
    if len(data) % 2:
        stream.write(b"\n")


def build(output):
    files = payload()
    metadata = {
        name: (source(f"debian/{name}"), mode)
        for name, mode in (("postinst", 0o755), ("prerm", 0o755), ("postrm", 0o755), ("triggers", 0o644))
    }
    size = sum((len(data) + 1023) // 1024 for data, _ in files.values())
    control = source("debian/control").rstrip(b"\n") + f"\nInstalled-Size: {size}\n".encode()
    metadata["control"] = (control, 0o644)
    checksums = "".join(
        f"{hashlib.md5(data, usedforsecurity=False).hexdigest()}  {name}\n"
        for name, (data, _) in sorted(files.items())
    )
    metadata["md5sums"] = (checksums.encode("ascii"), 0o644)

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("wb") as stream:
        stream.write(b"!<arch>\n")
        ar_member(stream, "debian-binary", b"2.0\n")
        ar_member(stream, "control.tar.gz", tarball(metadata))
        ar_member(stream, "data.tar.gz", tarball(files))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist" / f"{PACKAGE}.deb")
    output = parser.parse_args().output
    build(output)
    print(output)


if __name__ == "__main__":
    main()
