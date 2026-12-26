import os
from pathlib import Path
import tempfile
import unittest

from proxmox_storage_dependencies.nvme import apply_queues, update_connect


SOURCE = b"""package PVE::NVMeOF;
sub connect_path {
    run_command(
        [
            $NVME,
            'connect',
            '--transport=tcp',
        ],
        timeout => 30,
    );
}
1;
"""


class NvmeQueuesTests(unittest.TestCase):
    def test_add_change_and_disable_without_duplicate_options(self):
        configured = update_connect(SOURCE, 4)
        self.assertIn(b"'--nr-io-queues=4',", configured)
        self.assertEqual(update_connect(configured, 4), configured)
        changed = update_connect(configured, 8)
        self.assertEqual(changed, configured.replace(b"queues=4", b"queues=8"))
        self.assertEqual(update_connect(changed, 0), SOURCE)

    def test_inactive_setting_leaves_manual_argument_alone(self):
        manual = SOURCE.replace(b"'--transport=tcp',", b"'--nr-io-queues=6',")
        self.assertEqual(update_connect(manual, 0), manual)
        configured = update_connect(manual, 4)
        self.assertEqual(configured.count(b"--nr-io-queues"), 1)
        self.assertIn(b"--nr-io-queues=4", configured)

    def test_rejects_unrecognized_layout_or_ambiguous_option(self):
        for source in (
            SOURCE.replace(b"'connect'", b"'discover'"),
            SOURCE.replace(b"'--transport=tcp',", b"'--nr-io-queues', 6,"),
            SOURCE + SOURCE,
        ):
            with self.subTest(source=source), self.assertRaises(ValueError):
                update_connect(source, 4)

    @unittest.skipUnless(os.name == "posix", "requires Unix file metadata")
    def test_reapplies_after_package_replaces_module_and_preserves_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            module = Path(directory) / "NVMeOF.pm"
            module.write_bytes(SOURCE)
            module.chmod(0o644)
            self.assertTrue(apply_queues(4, module))
            self.assertEqual(module.stat().st_mode & 0o777, 0o644)
            self.assertFalse(apply_queues(4, module))
            replacement = module.with_suffix(".dpkg-new")
            replacement.write_bytes(SOURCE.replace(b"timeout => 30", b"timeout => 45"))
            replacement.replace(module)
            self.assertTrue(apply_queues(4, module))
            self.assertIn(b"'--nr-io-queues=4',", module.read_bytes())
            self.assertIn(b"timeout => 45", module.read_bytes())
