"""Build and publish the signed Storage Check APT repository."""

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit


CONFIG = Path(__file__).resolve().parent
PACKAGE = "proxmox-storage-dependencies"
SUITE = "trixie"
DIST = PurePosixPath("dists", SUITE)
IN_RELEASE = (DIST / "InRelease").as_posix()
KEYRING = "storage-check-archive-keyring.asc"
INSTALLER = "install.sh"
INDEX = PurePosixPath("main/binary-amd64/Packages")
STRONG_HASHES = {"SHA256": "sha256", "SHA512": "sha512"}


def run(*args, input=None):
    return subprocess.run(args, input=input, capture_output=True, check=True)


def fields(payload):
    return dict(re.findall(r"^(\S+?):[ \t]*([^\n]*(?:\n[ \t][^\n]*)*)", payload.decode(), re.M))


@dataclass(frozen=True)
class PackageVersion:
    version: str
    sha256: str


def package_version(artifact):
    control = fields(run("dpkg-deb", "--field", str(artifact)).stdout)
    if control.get("Package") != PACKAGE or control.get("Architecture") != "all" or not control.get("Version"):
        raise ValueError(f"expected an Architecture: all Debian package named {PACKAGE}")
    return PackageVersion(control["Version"], hashlib.sha256(artifact.read_bytes()).hexdigest())


def release_hashes(release, algorithm):
    hashes = fields(release).get(algorithm, "")
    for line in hashes.strip().splitlines():
        digest, size, name = line.split()
        path = PurePosixPath(name)
        expected_length = hashlib.new(STRONG_HASHES[algorithm]).digest_size * 2
        if path.is_absolute() or ".." in path.parts or not re.fullmatch(rf"[0-9a-f]{{{expected_length}}}", digest):
            raise ValueError(f"invalid {algorithm} entry for {name}")
        yield path, digest, int(size)


def hash_path(index, algorithm, digest):
    return DIST / index.parent / "by-hash" / algorithm / digest


def checked_index(path, data, algorithm, digest, size):
    if len(data) != size or hashlib.new(STRONG_HASHES[algorithm], data).hexdigest() != digest:
        raise ValueError(f"index does not match signed checksum: {path}")
    return data


def export_snapshot(artifact, destination, fingerprint, passphrase):
    with tempfile.TemporaryDirectory(prefix="storage-check-reprepro-") as directory:
        repo = Path(directory)
        (repo / "conf").mkdir()
        shutil.copyfile(CONFIG / "distributions", repo / "conf/distributions")
        run("reprepro", "-b", str(repo), "includedeb", SUITE, str(artifact))

        release = (repo / DIST / "Release").read_bytes()
        release = re.sub(rb"(?m)^Acquire-By-Hash:.*\n", b"", release)
        release = b"Acquire-By-Hash: yes\n" + release
        indices = {index for index, *_ in release_hashes(release, "SHA256")}
        expected = {PurePosixPath(f"main/binary-{arch}/Packages") for arch in ("amd64", "arm64")}
        if not expected <= indices:
            raise ValueError("reprepro did not generate both architecture indexes")

        destination.mkdir(parents=True, exist_ok=False)
        shutil.copytree(repo / "pool", destination / "pool")
        for algorithm in STRONG_HASHES:
            for index, digest, size in release_hashes(release, algorithm):
                path = destination / hash_path(index, algorithm, digest)
                path.parent.mkdir(parents=True, exist_ok=True)
                data = (repo / DIST / index).read_bytes()
                path.write_bytes(checked_index(index, data, algorithm, digest, size))

        unsigned = repo / DIST / "Release"
        unsigned.write_bytes(release)
        run("gpg", "--batch", "--no-tty", "--pinentry-mode", "loopback", "--passphrase-fd", "0",
            "--local-user", fingerprint, "--digest-algo", "SHA256", "--output", str(destination / IN_RELEASE),
            "--clearsign", str(unsigned), input=(passphrase + "\n").encode())
        key = run("gpg", "--batch", "--armor", "--export", fingerprint).stdout
        if not key:
            raise ValueError("no public signing key found for GPG_FINGERPRINT")
        (destination / KEYRING).write_bytes(key)
        shutil.copyfile(CONFIG.parent / INSTALLER, destination / INSTALLER)


def verify_release(data, fingerprint):
    result = run("gpg", "--batch", "--no-tty", "--status-fd", "2", "--decrypt", input=data)
    signatures = [line.split() for line in result.stderr.decode().splitlines()
                  if line.startswith("[GNUPG:] VALIDSIG ")]
    if len(signatures) != 1 or signatures[0][-1] != fingerprint:
        raise ValueError("current InRelease does not use the configured signing key")
    release = fields(result.stdout)
    if release.get("Codename") != SUITE or release.get("Acquire-By-Hash") != "yes":
        raise ValueError("current InRelease does not describe the expected repository")
    return result.stdout


class ConflictError(Exception):
    """The R2 object changed after it was read."""


class R2:
    def __init__(self, endpoint, bucket):
        account = urlsplit(endpoint)
        if (account.scheme != "https" or not account.hostname or account.username is not None
                or account.path not in ("", "/") or account.query or account.fragment):
            raise ValueError("R2_ENDPOINT must be the HTTPS account endpoint without a bucket or path")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket):
            raise ValueError("R2_BUCKET must be the bucket name without an object prefix")
        self.command = ["aws", "--endpoint-url", f"https://{account.netloc}", "--region", "auto",
                        "--no-cli-pager", "--output", "json", "s3api"]
        self.bucket = bucket

    def command_for(self, operation, key, *options):
        return run(*self.command, operation, "--bucket", self.bucket, "--key", key, *options)

    def get(self, key):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "response"
            try:
                result = self.command_for("get-object", key, str(target))
            except subprocess.CalledProcessError as error:
                if re.search(rb"\((?:NoSuchKey|NotFound|404)\)", error.stderr):
                    return None
                raise
            return target.read_bytes(), json.loads(result.stdout)["ETag"]

    def put(self, key, path, *, etag, immutable=False):
        if key == INSTALLER:
            content_type = "text/x-shellscript; charset=utf-8"
        elif key in (KEYRING, IN_RELEASE):
            content_type = "text/plain; charset=utf-8"
        else:
            content_type = "application/octet-stream"
        condition = ("--if-match", etag) if etag is not None else ("--if-none-match", "*")
        cache = "public, max-age=31536000, immutable" if immutable else "no-cache, max-age=0, must-revalidate"
        try:
            self.command_for("put-object", key, "--body", str(path), "--content-type", content_type,
                             "--cache-control", cache, *condition)
        except subprocess.CalledProcessError as error:
            if re.search(rb"\((?:PreconditionFailed|412|ConditionalRequestConflict|409)\)", error.stderr):
                raise ConflictError(f"concurrent update of {key}; retry with the current archive") from error
            raise


def put_once(store, key, path):
    try:
        store.put(key, path, etag=None, immutable=True)
    except ConflictError:
        current = store.get(key)
        if current is None or current[0] != path.read_bytes():
            raise ValueError(f"immutable archive object already exists with different content: {key}") from None


def current_version(store, data, fingerprint):
    release = verify_release(data, fingerprint)
    for index, digest, size in release_hashes(release, "SHA256"):
        if index == INDEX:
            path = hash_path(index, "SHA256", digest).as_posix()
            current = store.get(path)
            if current is None:
                raise ValueError(f"current signed index is missing: {path}")
            package = fields(checked_index(index, current[0], "SHA256", digest, size))
            if package.get("Package") != PACKAGE or not package.get("Version") or not package.get("SHA256"):
                raise ValueError("current signed index does not identify the expected package")
            return PackageVersion(package["Version"], package["SHA256"])
    raise ValueError("current InRelease does not identify the expected Packages index")


def should_advance(new, old):
    order = subprocess.run(("dpkg", "--compare-versions", new.version, "gt", old.version)).returncode
    if order == 0:
        return True
    if order != 1:
        raise ValueError("dpkg could not compare the archive versions")
    if new == old:
        return False
    raise ValueError(f"refusing to replace published version {old.version} with {new.version} or a different build")


def publish_snapshot(snapshot, store, fingerprint, package):
    current = store.get(IN_RELEASE)
    advance = current is None or should_advance(package, current_version(store, current[0], fingerprint))
    installer = store.get(INSTALLER)

    put_once(store, KEYRING, snapshot / KEYRING)
    if advance:
        for prefix in ("pool", DIST):
            for path in sorted((snapshot / prefix).rglob("*")):
                if path.is_file() and path != snapshot / IN_RELEASE:
                    put_once(store, path.relative_to(snapshot).as_posix(), path)
        # Both hashes and packages are readable before this signed entry point changes.
        store.put(IN_RELEASE, snapshot / IN_RELEASE, etag=current[1] if current else None)

    if installer is None or installer[0] != (snapshot / INSTALLER).read_bytes():
        store.put(INSTALLER, snapshot / INSTALLER, etag=installer[1] if installer else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact", type=Path)
    parser.add_argument("--stage-only", type=Path, metavar="DIR", help="generate a public archive in a new directory")
    args = parser.parse_args()
    fingerprint = os.environ.get("GPG_FINGERPRINT", "").upper()
    if not re.fullmatch(r"(?:[A-F0-9]{40}|[A-F0-9]{64})", fingerprint):
        parser.error("GPG_FINGERPRINT must be the full primary key fingerprint")

    passphrase = os.environ.pop("GPG_PASSPHRASE", "")
    os.environ.setdefault("AWS_REQUEST_CHECKSUM_CALCULATION", "when_required")
    os.environ.setdefault("AWS_RESPONSE_CHECKSUM_VALIDATION", "when_required")
    try:
        artifact = args.artifact.resolve(strict=True)
        package = package_version(artifact)
        if args.stage_only is not None:
            export_snapshot(artifact, args.stage_only, fingerprint, passphrase)
            print(f"Staged {PACKAGE} {package.version} in {args.stage_only}")
        else:
            store = R2(os.environ["R2_ENDPOINT"], os.environ["R2_BUCKET"])
            with tempfile.TemporaryDirectory(prefix="storage-check-publish-") as directory:
                snapshot = Path(directory) / "public"
                export_snapshot(artifact, snapshot, fingerprint, passphrase)
                publish_snapshot(snapshot, store, fingerprint, package)
            print(f"Published {PACKAGE} {package.version} in {SUITE}")
    except subprocess.CalledProcessError as error:
        print(error.stderr.decode(errors="replace") if error.stderr else str(error), file=sys.stderr)
        return 1
    except (ConflictError, ValueError, OSError, KeyError) as error:
        print(f"Publication failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
