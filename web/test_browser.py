"""Exercise native Proxmox navigation with an opt-in Chromium and vendor assets."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


WEB = Path(__file__).resolve().parent
BROWSER = os.environ.get("PVE_TEST_BROWSER")
ASSETS = os.environ.get("PVE_TEST_WEB_ASSETS")


@unittest.skipUnless(BROWSER and ASSETS, "set PVE_TEST_BROWSER and PVE_TEST_WEB_ASSETS")
class BrowserTest(unittest.TestCase):
    def test_storage_dependencies_opens_in_both_native_panels(self):
        with tempfile.TemporaryDirectory() as directory:
            test_path = Path(directory)
            for name in ("ext-all.js", "charts.js", "proxmoxlib.js", "pvemanagerlib.js"):
                shutil.copyfile(Path(ASSETS) / name, test_path / name)
            for name in ("test_browser.html", "storage-dependencies.js"):
                shutil.copyfile(WEB / name, test_path / name)
            result = subprocess.run(
                (BROWSER, "--headless", "--disable-gpu", "--disable-background-networking",
                 "--disable-component-update", "--disable-extensions", "--no-first-run",
                 "--virtual-time-budget=1500", f"--user-data-dir={test_path / 'profile'}", "--dump-dom",
                 (test_path / "test_browser.html").as_uri()),
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            report = result.stdout.partition('<pre id="result">')[2].partition('</pre>')[0]
            self.assertEqual(report, "PASS", report or result.stderr)
