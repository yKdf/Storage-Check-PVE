#!/usr/bin/python3
"""Install and remove the PVE 9 desktop and API entry points."""

import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile


API = Path('/usr/share/perl5/PVE/API2.pm')
TEMPLATE = Path('/usr/share/pve-manager/index.html.tpl')
ASSET = Path('/usr/share/pve-manager/js/storage-dependencies.js')
MANIFEST = Path('/var/lib/dpkg/info/pve-manager.md5sums')
BACKUPS = Path('/var/lib/proxmox-storage-dependencies/pve-backups')
LOCK = Path('/run/lock/proxmox-storage-dependencies-web.lock')

API_BLOCK = b'''# BEGIN proxmox-storage-dependencies
if (-f '/usr/share/perl5/PVE/StorageDependencies/API.pm') {
    eval {
        require PVE::StorageDependencies::API;
        PVE::StorageDependencies::API::mount();
        1;
    } or warn "Storage Dependencies API unavailable: $@";
}
# END proxmox-storage-dependencies
'''
TEMPLATE_BLOCK = b'''    <!-- BEGIN proxmox-storage-dependencies -->
    <script src="/pve2/js/storage-dependencies.js?v=%s"></script>
    <!-- END proxmox-storage-dependencies -->
'''
TEMPLATE_BLOCK_MATCH = re.compile(
    re.escape(TEMPLATE_BLOCK).replace(b'%s', b'[0-9a-f]{16}'),
)
MARKER = b'BEGIN proxmox-storage-dependencies'
API_ANCHOR = re.compile(rb'^1;[ \t]*\n?\Z', re.MULTILINE)
TEMPLATE_ANCHOR = re.compile(
    rb'^[ \t]*<script[^\n]*src="/pve2/js/pvemanagerlib\.js\?[^"\n]*"[^\n]*></script>[ \t]*\n',
    re.MULTILINE,
)


class UnsupportedIntegration(ValueError):
    """The installed PVE files cannot be patched safely."""


def checked_strip(path, content, block):
    clean, count = block.subn(b'', content)
    if count > 1 or MARKER in clean:
        raise ValueError(f'{path}: duplicate or modified extension marker')
    return clean


def api_source(content):
    content = checked_strip(API, content, re.compile(re.escape(API_BLOCK)))
    if not content.startswith(b'package PVE::API2;\n'):
        raise UnsupportedIntegration(f'{API}: unexpected package declaration')
    if not all(name in content for name in (b'PVE::API2::Cluster', b'PVE::API2::Nodes')):
        raise UnsupportedIntegration(f'{API}: expected API classes are missing')
    anchors = list(API_ANCHOR.finditer(content))
    if len(anchors) != 1:
        raise UnsupportedIntegration(f'{API}: expected terminal return statement is missing')
    offset = anchors[0].start()
    return content, content[:offset] + API_BLOCK + content[offset:]


def template_source(content, asset_digest):
    content = checked_strip(TEMPLATE, content, TEMPLATE_BLOCK_MATCH)
    anchors = list(TEMPLATE_ANCHOR.finditer(content))
    if len(anchors) != 1 or b"Ext.create('PVE.StdWorkspace')" not in content:
        raise UnsupportedIntegration(f'{TEMPLATE}: expected desktop script anchors are missing')
    offset = anchors[0].end()
    if offset >= content.index(b"Ext.create('PVE.StdWorkspace')"):
        raise UnsupportedIntegration(f'{TEMPLATE}: desktop boot occurs before the extension script')
    return content, content[:offset] + (TEMPLATE_BLOCK % asset_digest) + content[offset:]


def read_regular(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
        metadata = os.fstat(file.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f'{path}: expected a regular file')
        return file.read(), metadata


def atomic_write(path, content, mode, ownership=None):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f'.{path.name}.', delete=False) as file:
        temporary = Path(file.name)
        try:
            if ownership is not None:
                os.fchown(file.fileno(), *ownership)
            os.fchmod(file.fileno(), mode)
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def replace_vendor_file(path, previous, new):
    current, metadata = read_regular(path)
    if previous != current:
        raise ValueError(f'{path}: contents changed during integration')
    atomic_write(path, new, stat.S_IMODE(metadata.st_mode), (metadata.st_uid, metadata.st_gid))


def package_manifest():
    package = subprocess.run(
        ['/usr/bin/dpkg-query', '-W', '-f=${db:Status-Status} ${Version}', 'pve-manager'],
        capture_output=True, check=True, text=True, timeout=10,
    ).stdout.split()
    ready = {'installed', 'triggers-pending', 'triggers-awaited'}
    if len(package) != 2 or package[0] not in ready or not re.match(r'^(?:\d+:)?9\.', package[1]):
        raise UnsupportedIntegration('desktop and API integration require an installed pve-manager 9.x')
    manifest = {}
    for line in MANIFEST.read_text(encoding='ascii').splitlines():
        checksum, path = line.split(maxsplit=1)
        manifest[Path('/') / path] = checksum
    return manifest


def verify_api():
    verification = '''
        die "Storage Dependencies API did not register\n"
            unless $PVE::StorageDependencies::API::mounted;
        for my $path (qw(/cluster/storage-dependencies /nodes/test/storage-dependencies/config
                         /nodes/test/storage-dependencies/status)) {
            for my $method ($path =~ /status$/ ? ('GET') : ('GET', 'PUT')) {
                my ($class, $info) = PVE::API2->find_handler($method, $path, {});
                die "Storage Dependencies route $method $path did not register\n" unless $class;
                PVE::JSONSchema::validate_method_info($info);
            }
        }
    '''
    try:
        subprocess.run(['/usr/bin/perl', '-MPVE::API2', '-e', verification], check=True, timeout=30)
    except subprocess.SubprocessError as error:
        raise UnsupportedIntegration(f'API compatibility check failed: {error}') from error


def install():
    manifest = package_manifest()
    asset, _ = read_regular(ASSET)
    asset_digest = hashlib.sha256(asset).hexdigest()[:16].encode('ascii')
    api, _ = read_regular(API)
    template, _ = read_regular(TEMPLATE)
    api_clean, api_patched = api_source(api)
    template_clean, template_patched = template_source(template, asset_digest)
    for path, baseline in ((API, api_clean), (TEMPLATE, template_clean)):
        checksum = hashlib.md5(baseline, usedforsecurity=False).hexdigest()
        if checksum != manifest.get(path):
            raise UnsupportedIntegration(f'{path}: does not match the installed pve-manager package')

    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write(BACKUPS / API.name, api_clean, 0o600)
    atomic_write(BACKUPS / TEMPLATE.name, template_clean, 0o600)
    api_changed = api != api_patched
    if api_changed:
        replace_vendor_file(API, api, api_patched)
    try:
        verify_api()
        if template != template_patched:
            replace_vendor_file(TEMPLATE, template, template_patched)
    except (OSError, ValueError, subprocess.SubprocessError):
        if api_changed:
            replace_vendor_file(API, api_patched, api)
        raise


def remove():
    errors = []
    for path, block in ((TEMPLATE, TEMPLATE_BLOCK_MATCH), (API, re.compile(re.escape(API_BLOCK)))):
        try:
            current, _ = read_regular(path)
            baseline = checked_strip(path, current, block)
            if baseline != current:
                replace_vendor_file(path, current, baseline)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as error:
            errors.append(str(error))
    if errors:
        raise ValueError('\n'.join(errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('install', 'remove'))
    args = parser.parse_args()
    try:
        lock = os.open(LOCK, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(lock, 'wb') as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            if args.operation == 'install':
                try:
                    install()
                except UnsupportedIntegration as error:
                    remove()
                    print(f'Storage Dependencies integration skipped: {error}', file=sys.stderr)
                    return 3
            else:
                remove()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f'Storage Dependencies integration: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
