import contextlib
import importlib.machinery
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch


ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / "libexec" / name))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class BootTest(unittest.TestCase):
    def setUp(self):
        self.boot = load_script("boot")

    def test_managed_boot_only_arms_scheduler(self):
        with patch.object(self.boot, "backend", side_effect=["managed", ""]) as backend:
            with patch.object(self.boot.os, "execv") as native:
                self.assertEqual(self.boot.main(), 0)
        self.assertEqual(backend.call_args_list, [call("boot-mode"), call("arm")])
        native.assert_not_called()

    def test_disabled_boot_disarms_before_running_native_startall(self):
        with patch.object(self.boot, "backend", side_effect=["native", ""]) as backend:
            with patch.object(self.boot.os, "execv") as native:
                self.assertEqual(self.boot.main(), 0)
        self.assertEqual(backend.call_args_list, [call("boot-mode"), call("disarm")])
        native.assert_called_once_with(self.boot.NATIVE[0], self.boot.NATIVE)

    def test_bad_configuration_cannot_release_native_autostart(self):
        with patch.object(self.boot, "backend", side_effect=RuntimeError("broken config")):
            with patch.object(self.boot.os, "execv") as native, contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(self.boot.main(), 0)
        native.assert_not_called()
        self.assertIn("broken config", err.getvalue())


class BootIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.integration = load_script("integrate-boot")
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.drop_in = Path(directory, "pve-guests.service.d", "90-proxmox-storage-dependencies.conf")
        self.vendor = Path("/usr/lib/systemd/system/pve-guests.service")
        self.vendor_contents = f"[Unit]\n[Service]\nType=oneshot\nExecStart={self.integration.NATIVE_START}\n"
        self.inspect = self.enterContext(patch.object(
            self.integration, "inspect_unit", return_value=[(self.vendor, self.vendor_contents)],
        ))
        self.enterContext(patch.object(self.integration, "TEMPLATE", ROOT / "systemd" / "pve-guests.conf"))
        self.enterContext(patch.object(self.integration, "DROP_IN", self.drop_in))

    @unittest.skipUnless(hasattr(os, "fchmod"), "Linux package installation")
    def test_install_is_idempotent_and_remove_preserves_native_fragment(self):
        self.assertTrue(self.integration.install())
        self.inspect.return_value.append((self.drop_in, self.drop_in.read_text()))
        self.assertFalse(self.integration.install())
        self.assertTrue(self.integration.remove())
        self.assertFalse(self.integration.remove())
        self.assertFalse(self.drop_in.exists())

    def test_admin_start_override_is_rejected(self):
        admin_override = self.drop_in.parent / "25-admin.conf"
        self.inspect.return_value.append((admin_override, "[Service]\nExecStart=\nExecStart=/custom\n"))
        with self.assertRaisesRegex(ValueError, "another drop-in"):
            self.integration.install()
        self.assertFalse(self.drop_in.exists())

    def test_remove_preserves_unmarked_file(self):
        self.drop_in.parent.mkdir()
        self.drop_in.write_text("[Service]\nExecStart=/custom\n")
        self.assertFalse(self.integration.remove())
        self.assertIn("/custom", self.drop_in.read_text())

    def test_different_vendor_command_is_rejected(self):
        self.inspect.return_value = [(self.vendor, "[Service]\nType=oneshot\nExecStart=/new-upstream\n")]
        with self.assertRaisesRegex(ValueError, "unrecognized vendor"):
            self.integration.install()


@unittest.skipUnless(os.name == "posix", "requires Debian-style maintainer scripts")
class PackageStartupTest(unittest.TestCase):
    def run_postinst(self, policy_status):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            systemd = root / "systemd"
            systemd.mkdir()
            log = root / "calls"
            for name in ("integrate-boot", "integrate-web", "systemd-tmpfiles", "systemctl", "deb-systemd-invoke", "policy-rc.d", "python3"):
                status = policy_status if name == "policy-rc.d" else 0
                command = root / name
                command.write_text(f'#!/bin/sh\nprintf "%s\\n" "{name} $*" >> "$CALL_LOG"\nexit {status}\n')
                command.chmod(0o755)
            script = (ROOT / "debian" / "postinst").read_text()
            script = script.replace("/usr/lib/proxmox-storage-dependencies", str(root))
            script = script.replace("/run/systemd/system", str(systemd))
            script = script.replace("/usr/sbin/policy-rc.d", str(root / "policy-rc.d"))
            script = script.replace("/usr/bin/python3", str(root / "python3"))
            env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", CALL_LOG=str(log))
            subprocess.run(("/bin/sh", "-c", script, "postinst", "configure"), check=True, env=env)
            return log.read_text().splitlines()

    def test_starts_static_scheduler_explicitly(self):
        unit = "proxmox-storage-dependencies.service"
        calls = self.run_postinst(policy_status=0)
        self.assertLess(
            calls.index("python3 -m proxmox_storage_dependencies nvme-queues"),
            calls.index("systemctl try-restart pvedaemon.service pveproxy.service"),
        )
        self.assertLess(calls.index(f"policy-rc.d {unit} start"), calls.index(f"systemctl --no-block start {unit}"))
        self.assertNotIn(f"deb-systemd-invoke start {unit}", calls)

    def test_policy_can_deny_live_start(self):
        unit = "proxmox-storage-dependencies.service"
        calls = self.run_postinst(policy_status=101)
        self.assertIn(f"policy-rc.d {unit} start", calls)
        self.assertNotIn(f"systemctl --no-block start {unit}", calls)


if __name__ == "__main__":
    unittest.main()
