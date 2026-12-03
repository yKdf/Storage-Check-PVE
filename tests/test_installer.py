import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


INSTALLER = Path(__file__).resolve().parents[1] / "install.sh"
GPG = shutil.which("gpg")


@unittest.skipUnless(sys.platform.startswith("linux") and GPG, "requires Debian-style tools and GnuPG")
class InstallerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.keys = Path(directory)
        homedir = cls.keys / "gpg"
        homedir.mkdir(mode=0o700)
        if shutil.which("gpgconf"):
            cls.addClassCleanup(subprocess.run, ["gpgconf", "--homedir", str(homedir), "--kill", "gpg-agent"])
        gpg = [GPG, "--no-options", "--batch", "--homedir", str(homedir)]
        cls.fingerprints = []
        for number in range(2):
            uid = f"Storage Check Test {number} <test-{number}@example.invalid>"
            subprocess.run([*gpg, "--pinentry-mode", "loopback", "--passphrase", "",
                            "--quick-generate-key", uid, "ed25519", "sign", "1d"],
                           check=True, capture_output=True)
            key = cls.keys / f"key-{number}.asc"
            subprocess.run([*gpg, "--armor", "--output", str(key), "--export", uid],
                           check=True, capture_output=True)
            info = subprocess.check_output([*gpg, "--with-colons", "--fingerprint", uid],
                                           text=True, stderr=subprocess.DEVNULL)
            cls.fingerprints.append(next(row.split(":")[9] for row in info.splitlines() if row.startswith("fpr:")))

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.keyring = self.root / "keyrings" / "storage-check-archive-keyring.gpg"
        self.sources = self.root / "sources.list.d" / "storage-check.sources"
        self.log = self.root / "apt.log"
        os_release = self.root / "os-release"
        os_release.write_text("ID=debian\nVERSION_ID=13\nVERSION_CODENAME=trixie\n", encoding="ascii")
        script = INSTALLER.read_text(encoding="utf-8").replace("(( EUID == 0 ))", "true")
        for original, temporary in (("/etc/os-release", os_release),
                                    ("/etc/apt/keyrings/storage-check-archive-keyring.gpg", self.keyring),
                                    ("/etc/apt/sources.list.d/storage-check.sources", self.sources)):
            script = script.replace(original, str(temporary))
        self.script = self.root / "install.sh"
        self.script.write_text(script, encoding="utf-8")

        commands = {
            "dpkg-query": '''
name=${!#}
if [[ "$name" == pve-manager ]]; then
    printf 'installed %s' "$TEST_PVE_VERSION"
elif [[ "$name" == "$TEST_MISSING_DEPENDENCY" ]]; then
    exit 1
else
    printf installed
fi
''',
            "curl": '''
while [[ "$1" != --output ]]; do shift; done
[[ "$3" == 'https://packages.infcraft.net/storage-check-archive-keyring.asc' ]]
cp -- "$TEST_DOWNLOAD_KEY" "$2"
''',
            "apt-get": '''printf '%s\\n' "$*" >> "$TEST_APT_LOG"\n''',
        }
        for name, content in commands.items():
            path = self.root / name
            path.write_text(f"#!/bin/bash\nset -eu\n{content}", encoding="ascii")
            path.chmod(0o755)

    def install(self, *args, key=0, version="9.2.28", missing=""):
        env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}", TEST_APT_LOG=str(self.log),
                   TEST_PVE_VERSION=version, TEST_MISSING_DEPENDENCY=missing,
                   TEST_DOWNLOAD_KEY=str(self.keys / f"key-{key}.asc"))
        # Read the installer on stdin like the documented curl-to-bash command.
        return subprocess.run(["bash", "-s", "--", *args], input=self.script.read_text(encoding="utf-8"),
                              text=True, capture_output=True, env=env)

    def test_writes_a_scoped_source_once_and_updates_apt_on_each_run(self):
        for _ in range(2):
            result = self.install("--fingerprint", self.fingerprints[0].lower())
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(self.sources.parent.glob("*.sources")), [self.sources])
        self.assertIn(f"Signed-By: {self.keyring} {self.fingerprints[0]}", self.sources.read_text())
        self.assertIn("By-Hash: force", self.sources.read_text())
        self.assertEqual(self.keyring.stat().st_mode & 0o777, 0o644)
        self.assertEqual(self.log.read_text().splitlines(), ["-o APT::Update::Error-Mode=any update"] * 2)

    def test_refuses_changed_key_without_replacing_configuration(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        before = self.keyring.read_bytes(), self.sources.read_bytes(), self.log.read_bytes()
        result = self.install(key=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("difere da chave instalada", result.stderr)
        self.assertEqual((self.keyring.read_bytes(), self.sources.read_bytes(), self.log.read_bytes()), before)

    def test_refuses_unexpected_fingerprint_before_adding_repository(self):
        result = self.install("--fingerprint", self.fingerprints[1])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("difere do fingerprint informado", result.stderr)
        self.assertFalse(self.sources.exists())
        self.assertFalse(self.log.exists())

    def test_checks_host_compatibility_before_modifying_apt(self):
        result = self.install(version="8.4.5")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exige Proxmox VE 9", result.stderr)
        self.assertFalse(self.sources.exists())
        self.assertFalse(self.log.exists())

    def test_can_install_a_missing_dependency_before_adding_the_source(self):
        result = self.install(missing="gpg")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.log.read_text().splitlines(), ["-o APT::Update::Error-Mode=any update",
                                                           "-y install --no-install-recommends gpg",
                                                           "-o APT::Update::Error-Mode=any update"])
