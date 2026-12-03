"""Exercise atomic publication and consumption by a real APT client."""

from functools import partial
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("storage_check_repository", ROOT / "apt/repository.py")
repository = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = repository
SPEC.loader.exec_module(repository)


class ObjectStore:
    def __init__(self):
        self.data = {}
        self.writes = []
        self.fail_entry_point = False

    def get(self, key):
        return self.data.get(key)

    def put(self, key, path, *, etag, immutable=False):
        del immutable  # Only object content and compare-and-swap affect these tests.
        previous = self.get(key)
        if (key == repository.IN_RELEASE and self.fail_entry_point) or etag != (previous[1] if previous else None):
            raise repository.ConflictError(key)
        data = path.read_bytes()
        self.data[key] = (data, hashlib.sha256(data).hexdigest())
        self.writes.append(key)


class R2EndpointTests(unittest.TestCase):
    def test_bucket_and_root_object_key_are_passed_separately(self):
        endpoint = "https://account-id.r2.cloudflarestorage.com"
        store = repository.R2(endpoint + "/", "storage-check")
        with patch.object(repository, "run") as aws:
            store.command_for("put-object", "install.sh")
        arguments = aws.call_args.args
        self.assertEqual(arguments[1:3], ("--endpoint-url", endpoint))
        self.assertEqual(arguments[-5:], ("put-object", "--bucket", "storage-check", "--key", "install.sh"))

    def test_rejects_bucket_in_the_endpoint_path(self):
        with self.assertRaisesRegex(ValueError, "R2_ENDPOINT.*without a bucket or path"):
            repository.R2("https://account-id.r2.cloudflarestorage.com/storage-check", "storage-check")

    def test_rejects_object_prefix_in_the_bucket_name(self):
        with self.assertRaisesRegex(ValueError, "R2_BUCKET.*without an object prefix"):
            repository.R2("https://account-id.r2.cloudflarestorage.com", "storage-check/apt")


@unittest.skipUnless(all(shutil.which(tool) for tool in ("reprepro", "gpg", "gpgconf", "dpkg-deb", "apt-get", "apt-cache")),
                     "requires reprepro, GnuPG, dpkg and APT")
class RepositoryIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root.chmod(0o755)
        home = self.root / "gnupg"
        home.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, {"GNUPGHOME": str(home)}))
        self.addCleanup(subprocess.run, ("gpgconf", "--kill", "gpg-agent"), check=False, capture_output=True)
        repository.run("gpg", "--batch", "--pinentry-mode", "loopback", "--passphrase", "",
                       "--quick-generate-key", "Storage Check Test <test@example.invalid>", "ed25519", "sign", "0")
        keys = repository.run("gpg", "--batch", "--with-colons", "--list-keys").stdout.decode()
        self.fingerprint = next(row.split(":")[9] for row in keys.splitlines() if row.startswith("fpr:"))

    def package(self, version):
        package = self.root / f"package-{version}"
        control = package / "DEBIAN/control"
        control.parent.mkdir(parents=True)
        control.write_text(f"Package: {repository.PACKAGE}\nVersion: {version}\n"
                           "Architecture: all\nSection: admin\nPriority: optional\n"
                           "Maintainer: Storage Check Test <test@example.invalid>\nDescription: Archive test\n")
        artifact = self.root / f"package-{version}.deb"
        repository.run("dpkg-deb", "-Zgzip", "--build", "--root-owner-group", str(package), str(artifact))
        snapshot = self.root / f"public-{version}"
        release = repository.package_version(artifact)
        try:
            repository.export_snapshot(artifact, snapshot, self.fingerprint, "")
        except subprocess.CalledProcessError as error:
            self.fail(error.stderr.decode(errors="replace"))
        return artifact, snapshot, release

    def test_repository_is_signed_and_clients_follow_retained_hash_indexes(self):
        _artifact, snapshot, release = self.package("0.1.0")
        store = ObjectStore()
        repository.publish_snapshot(snapshot, store, self.fingerprint, release)
        old_hashes = {key for key in store.data if "/by-hash/" in key}
        self.assertTrue(old_hashes)
        self.assertEqual(store.writes[-2:], [repository.IN_RELEASE, repository.INSTALLER])

        artifact, snapshot, release = self.package("0.2.0")
        repository.publish_snapshot(snapshot, store, self.fingerprint, release)
        self.assertTrue(old_hashes <= store.data.keys())
        self.assertEqual(store.writes[-1], repository.IN_RELEASE)
        self.assertEqual(repository.current_version(store, store.get(repository.IN_RELEASE)[0], self.fingerprint), release)

        requests = []

        class Handler(SimpleHTTPRequestHandler):
            def log_request(self, code="-", size="-"):
                requests.append((self.path, code))

        mirror = self.root / "mirror"
        for key, (content, _etag) in store.data.items():
            path = mirror / key
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(mirror)))
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.shutdown)

        source = self.root / "storage-check.sources"
        key = mirror / repository.KEYRING
        source.write_text(f"Types: deb\nURIs: http://127.0.0.1:{server.server_port}\n"
                          "Suites: trixie\nComponents: main\nArchitectures: amd64\nBy-Hash: force\n"
                          f"Signed-By: {key} {self.fingerprint}\n")
        status = self.root / "status"
        status.write_text(f"Package: {repository.PACKAGE}\nStatus: install ok installed\n"
                          "Architecture: all\nVersion: 0.1.0\nDescription: Previously installed test build\n"
                          "Maintainer: Storage Check Test <test@example.invalid>\n")
        (self.root / "lists/partial").mkdir(parents=True)
        (self.root / "cache/archives/partial").mkdir(parents=True)
        conf_dir = self.root / "empty-conf"
        conf_dir.mkdir()
        config = self.root / "apt.conf"
        config.write_text(f'Dir::Etc::Parts "{conf_dir}";\nDir::Etc::Main "-";\n')
        env = dict(os.environ, APT_CONFIG=str(config))
        options = (
            "-o", f"Dir::Etc::sourcelist={source}", "-o", "Dir::Etc::sourceparts=-",
            "-o", f"Dir::State::lists={self.root / 'lists'}", "-o", f"Dir::State::status={status}",
            "-o", f"Dir::Cache={self.root / 'cache'}", "-o", "Debug::NoLocking=true",
            "-o", "Acquire::Languages=none", "-o", "APT::Update::Error-Mode=any",
        )
        update = subprocess.run(("apt-get", *options, "update"), env=env, capture_output=True, text=True)
        self.assertEqual(update.returncode, 0, update.stdout + update.stderr)
        policy = subprocess.check_output(("apt-cache", *options, "policy", repository.PACKAGE), env=env)
        self.assertIn(b"Installed: 0.1.0", policy)
        self.assertIn(b"Candidate: 0.2.0", policy)
        download = subprocess.run(("apt-get", *options, "download", repository.PACKAGE), cwd=self.root, env=env,
                                  capture_output=True, text=True)
        self.assertEqual(download.returncode, 0, download.stdout + download.stderr)
        self.assertEqual((self.root / f"{repository.PACKAGE}_0.2.0_all.deb").read_bytes(), artifact.read_bytes())
        self.assertTrue(any("/by-hash/" in path and status == 200 for path, status in requests))

    def test_failed_entry_point_keeps_previous_release_available(self):
        _artifact, snapshot, previous = self.package("0.1.0")
        store = ObjectStore()
        repository.publish_snapshot(snapshot, store, self.fingerprint, previous)
        pointer = store.get(repository.IN_RELEASE)

        _artifact, candidate, newer = self.package("0.2.0")
        store.fail_entry_point = True
        with self.assertRaises(repository.ConflictError):
            repository.publish_snapshot(candidate, store, self.fingerprint, newer)
        self.assertEqual(store.get(repository.IN_RELEASE), pointer)
        self.assertEqual(repository.current_version(store, pointer[0], self.fingerprint), previous)

        store.fail_entry_point = False
        repository.publish_snapshot(candidate, store, self.fingerprint, newer)
        with self.assertRaisesRegex(ValueError, "refusing to replace"):
            repository.publish_snapshot(snapshot, store, self.fingerprint, previous)


@unittest.skipUnless(shutil.which("dpkg"), "requires dpkg version comparisons")
class VersionTests(unittest.TestCase):
    def test_republish_same_version_only_if_bytes_are_identical(self):
        previous = repository.PackageVersion("0.2.0", "old digest")
        self.assertFalse(repository.should_advance(previous, previous))
        self.assertTrue(repository.should_advance(repository.PackageVersion("0.2.1", "new digest"), previous))
        with self.assertRaisesRegex(ValueError, "refusing to replace"):
            repository.should_advance(repository.PackageVersion("0.2.0", "new digest"), previous)


if __name__ == "__main__":
    unittest.main()
