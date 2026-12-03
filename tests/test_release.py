"""Exercise release tag verification without publishing a GitHub release."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
COMMIT = "1" * 40
TAG_OBJECT = "2" * 40
OTHER_COMMIT = "3" * 40
REPOSITORY = "fixture/storage-check"


@unittest.skipUnless(os.name == "posix" and shutil.which("dpkg-deb"), "requires a Debian build environment")
class ReleaseTagTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        package = cls.directory / "dist/proxmox-storage-dependencies.deb"
        subprocess.run((sys.executable, ROOT / "tools/build_deb.py", "--output", package), check=True, capture_output=True)
        version = subprocess.check_output(("dpkg-deb", "-f", package, "Version"), text=True).strip()
        cls.tag = f"v{version}"
        checksum = hashlib.sha256(package.read_bytes()).hexdigest()
        package.with_name("SHA256SUMS").write_text(f"{checksum}  {package.name}\n", encoding="ascii")

    def run_publisher(self, *targets):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        responses = dict(targets)
        log = directory / "calls"
        gh = directory / "gh"
        gh.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
with Path(os.environ["CALLS"]).open("a") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] == "api":
    print(*json.loads(os.environ["RESPONSES"])[args[1]], sep="\\t")
elif args[:2] == ["release", "view"]:
    sys.exit(1)
elif args[:2] != ["release", "create"]:
    sys.exit(2)
''', encoding="ascii")
        git = directory / "git"
        git.write_text(f'#!/bin/sh\n[ "$*" = "rev-parse HEAD" ] && printf "%s\\n" {COMMIT}\n', encoding="ascii")
        for executable in (gh, git):
            executable.chmod(0o755)

        env = dict(os.environ, PACKAGE_TAG=self.tag, GITHUB_REPOSITORY=REPOSITORY, CALLS=str(log),
                   RESPONSES=json.dumps(responses), PATH=f"{directory}:{os.environ['PATH']}")
        result = subprocess.run(("bash", ROOT / ".github/scripts/publish-release.sh"), cwd=self.directory,
                                capture_output=True, text=True, env=env)
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        return result, [args[:2] for args in calls]

    def test_annotated_tag_resolves_to_the_built_commit(self):
        ref = f"repos/{REPOSITORY}/git/ref/tags/{self.tag}"
        object_path = f"repos/{REPOSITORY}/git/tags/{TAG_OBJECT}"
        result, calls = self.run_publisher((ref, ("tag", TAG_OBJECT)), (object_path, ("commit", COMMIT)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [["api", ref], ["api", object_path], ["release", "view"], ["release", "create"]])

    def test_lightweight_tag_resolves_directly_to_the_commit(self):
        ref = f"repos/{REPOSITORY}/git/ref/tags/{self.tag}"
        result, calls = self.run_publisher((ref, ("commit", COMMIT)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [["api", ref], ["release", "view"], ["release", "create"]])

    def test_changed_tag_cannot_publish_the_package(self):
        ref = f"repos/{REPOSITORY}/git/ref/tags/{self.tag}"
        result, calls = self.run_publisher((ref, ("commit", OTHER_COMMIT)))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no longer matches the commit that was built", result.stderr)
        self.assertEqual(calls, [["api", ref]])

    def download_assets(self, *, manifest=None, tag=None, draft=False):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        assets = self.directory / "dist"
        gh = directory / "gh"
        gh.write_text('''#!/usr/bin/env python3
import os, shutil, sys
from pathlib import Path

args = sys.argv[1:]
assert args[2:5] == [os.environ["PACKAGE_TAG"], "--repo", os.environ["GITHUB_REPOSITORY"]]
if args[:2] == ["release", "view"]:
    print(os.environ["RELEASE_DRAFT"])
elif args[:2] == ["release", "download"]:
    assert args[5:] == ["--pattern", "proxmox-storage-dependencies.deb", "--pattern", "SHA256SUMS", "--dir", "dist"]
    shutil.copyfile(Path(os.environ["ASSETS"]) / "proxmox-storage-dependencies.deb",
                    "dist/proxmox-storage-dependencies.deb")
    Path("dist/SHA256SUMS").write_text(os.environ["RELEASE_MANIFEST"])
else:
    sys.exit(2)
''', encoding="ascii")
        gh.chmod(0o755)
        env = dict(os.environ, PACKAGE_TAG=tag or self.tag, GITHUB_REPOSITORY=REPOSITORY,
                   ASSETS=str(assets), RELEASE_DRAFT=json.dumps(draft), PATH=f"{directory}:{os.environ['PATH']}",
                   RELEASE_MANIFEST=manifest if manifest is not None else (assets / "SHA256SUMS").read_text())
        result = subprocess.run(("bash", ROOT / ".github/scripts/download-release.sh"), cwd=directory,
                                capture_output=True, text=True, env=env)
        return result, directory / "dist" / "proxmox-storage-dependencies.deb"

    def test_recovery_uses_the_published_package_bytes(self):
        result, downloaded = self.download_assets()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(downloaded.read_bytes(), (self.directory / "dist" / downloaded.name).read_bytes())

    def test_recovery_rejects_corrupted_assets(self):
        result, _ = self.download_assets(manifest=f"{'0' * 64}  proxmox-storage-dependencies.deb\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("computed checksum did NOT match", result.stderr)

    def test_recovery_rejects_a_manifest_for_another_file(self):
        result, _ = self.download_assets(manifest=f"{'0' * 64}  ../unrelated\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must identify exactly", result.stderr)

    def test_recovery_rejects_wrong_version_and_draft_release(self):
        result, _ = self.download_assets(tag="v0.0.0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match the Debian package version", result.stderr)
        result, downloaded = self.download_assets(draft=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("before deploying its assets", result.stderr)
        self.assertFalse(downloaded.exists())
