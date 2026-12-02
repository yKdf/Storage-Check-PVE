import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import integrate


API_SOURCE = b'''package PVE::API2;
use PVE::API2::Cluster;
use PVE::API2::Nodes;
1;
'''
TEMPLATE_SOURCE = b'''<!DOCTYPE html>
    <script type="text/javascript" src="/pve2/js/pvemanagerlib.js?ver=[% version %]"></script>
    <script>Ext.onReady(function() { Ext.create('PVE.StdWorkspace');});</script>
'''


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        workspace = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(workspace)
        self.api = root / 'API2.pm'
        self.template = root / 'index.html.tpl'
        self.asset = root / 'storage-dependencies.js'
        self.backups = root / 'backups'
        self.api.write_bytes(API_SOURCE)
        self.template.write_bytes(TEMPLATE_SOURCE)
        self.asset.write_bytes(b'/* desktop integration */')
        self.enterContext(patch.multiple(
            integrate, API=self.api, TEMPLATE=self.template, ASSET=self.asset, BACKUPS=self.backups,
        ))
        self.manifest = {
            self.api: hashlib.md5(API_SOURCE, usedforsecurity=False).hexdigest(),
            self.template: hashlib.md5(TEMPLATE_SOURCE, usedforsecurity=False).hexdigest(),
        }
        self.enterContext(patch.object(integrate, 'package_manifest', return_value=self.manifest))
        self.verify = self.enterContext(patch.object(integrate, 'verify_api'))

    def test_install_is_idempotent_and_reversible(self):
        self.api.chmod(0o640)
        integrate.install()
        after_install = self.api.read_bytes(), self.template.read_bytes()
        self.assertEqual(after_install[0].count(integrate.MARKER), 1)
        self.assertEqual(after_install[1].count(integrate.MARKER), 1)
        integrate.install()
        self.assertEqual((self.api.read_bytes(), self.template.read_bytes()), after_install)
        self.assertEqual((self.backups / self.api.name).read_bytes(), API_SOURCE)
        self.assertEqual((self.backups / self.template.name).read_bytes(), TEMPLATE_SOURCE)
        integrate.remove()
        self.assertEqual(self.api.read_bytes(), API_SOURCE)
        self.assertEqual(self.template.read_bytes(), TEMPLATE_SOURCE)
        self.assertEqual(self.api.stat().st_mode & 0o777, 0o640)

    def test_modified_vendor_files_are_preserved_on_removal(self):
        integrate.install()
        with self.template.open('ab') as file:
            file.write(b'<!-- local change -->\n')
        integrate.remove()
        self.assertEqual(self.template.read_bytes(), TEMPLATE_SOURCE + b'<!-- local change -->\n')

    def test_package_fingerprint_mismatch_has_no_side_effects(self):
        updated = TEMPLATE_SOURCE + b'<!-- local change -->\n'
        self.template.write_bytes(updated)
        with self.assertRaises(integrate.UnsupportedIntegration):
            integrate.install()
        self.assertEqual(self.api.read_bytes(), API_SOURCE)
        self.assertEqual(self.template.read_bytes(), updated)
        self.verify.assert_not_called()

    def test_api_compatibility_failure_rolls_back_partial_integration(self):
        self.verify.side_effect = integrate.UnsupportedIntegration('incompatible registry')
        with self.assertRaises(integrate.UnsupportedIntegration):
            integrate.install()
        self.assertEqual(self.api.read_bytes(), API_SOURCE)
        self.assertEqual(self.template.read_bytes(), TEMPLATE_SOURCE)

    def test_manager_upgrade_replaces_the_backup_with_the_new_vendor_file(self):
        integrate.install()
        upgraded = API_SOURCE.replace(b'1;\n', b'# New vendor release\n1;\n')
        self.api.write_bytes(upgraded)
        self.manifest[self.api] = hashlib.md5(upgraded, usedforsecurity=False).hexdigest()
        integrate.install()
        self.assertEqual((self.backups / self.api.name).read_bytes(), upgraded)
        integrate.remove()
        self.assertEqual(self.api.read_bytes(), upgraded)


if __name__ == '__main__':
    unittest.main()
