"""Exercise reversible integration against unmodified pve-manager .deb files."""

import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from test_boot import ROOT, load_script


PVE_DEBS = [Path(value) for value in os.environ.get("PVE_MANAGER_DEBS", "").split(os.pathsep) if value]


@unittest.skipUnless(PVE_DEBS, "set PVE_MANAGER_DEBS to test genuine Proxmox package files")
class VendorFileTest(unittest.TestCase):
    def test_native_unit_and_web_round_trip(self):
        boot = load_script("integrate-boot")
        spec = importlib.util.spec_from_file_location("integrate_web", ROOT / "web" / "integrate.py")
        web = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(web)
        for package in PVE_DEBS:
            with self.subTest(package=package), tempfile.TemporaryDirectory() as directory:
                subprocess.run(("dpkg-deb", "-x", str(package), directory), check=True)
                tree = Path(directory)
                vendor = tree / "usr/lib/systemd/system/pve-guests.service"
                api = tree / web.API.relative_to("/")
                template = tree / web.TEMPLATE.relative_to("/")
                self.assertTrue(boot.compatible_vendor(vendor.read_text()))
                api_clean, api_patched = web.api_source(api.read_bytes())
                template_clean, template_patched = web.template_source(template.read_bytes(), b"0123456789abcdef")
                self.assertEqual(api_clean, api.read_bytes())
                self.assertEqual(template_clean, template.read_bytes())
                self.assertEqual(web.api_source(api_patched), (api_clean, api_patched))
                self.assertEqual(web.template_source(template_patched, b"0123456789abcdef"),
                                 (template_clean, template_patched))


if __name__ == "__main__":
    unittest.main()
