use strict;
use warnings;

use Test::More;

BEGIN {
    eval { require PVE::Storage; require PVE::LXC::Config; require PVE::QemuConfig; 1 } or do {
        my $error = $@;
        plan skip_all => 'native Proxmox VE guest/storage Perl modules are required'
            if $error =~ /^Can't locate PVE\/(?:Storage|LXC\/Config|QemuConfig)\.pm /;
        die $error;
    };
}

use PVE::StorageDependencies::Volumes;

my $cfg = {
    ids => {
        nas => { type => 'nfs', path => '/mnt/pve/nas' },
        snippets => { type => 'dir', path => '/snippets' },
        'local-lvm' => { type => 'lvmthin' },
        san => { type => 'lvm', base => 'iscsi:0.0.0.scsi-example' },
        iscsi => { type => 'iscsi' },
    },
};

my $vm = {
    scsi0 => 'local-lvm:vm-100-disk-0,size=8G',
    ide1 => 'nas:100/vm-100-cloudinit.qcow2,media=cdrom',
    ide2 => 'nas:iso/os.iso,media=cdrom',
    ide3 => 'none,media=cdrom',
    tpmstate0 => 'local-lvm:vm-100-disk-1,size=4M,version=v2.0',
    efidisk0 => 'local-lvm:vm-100-disk-2,efitype=4m,size=4M',
    cicustom => 'user=snippets:snippets/user.yml',
    hookscript => 'snippets:snippets/hook.pl',
    unused0 => 'old-storage:vm-100-disk-3',
    snapshots => { old => { scsi0 => 'old-storage:vm-100-disk-3' } },
    pending => { scsi1 => 'san:vm-100-disk-4' },
};

my $deps = PVE::StorageDependencies::Volumes::get_dependencies('qemu', $vm, $cfg);
is_deeply($deps, {
    nas => ['nas:100/vm-100-cloudinit.qcow2', 'nas:iso/os.iso'],
    'local-lvm' => ['local-lvm:vm-100-disk-0', 'local-lvm:vm-100-disk-1', 'local-lvm:vm-100-disk-2'],
    snippets => ['snippets:snippets/hook.pl', 'snippets:snippets/user.yml'],
    san => ['san:vm-100-disk-4'],
    iscsi => ['iscsi:0.0.0.scsi-example'],
}, 'VM includes attached storage, ISO, EFI, TPM, snippets, and pending LVM base chain');

$vm->{vmstate} = 'nas:100/vm-100-state-suspend.raw';
my $resume = PVE::StorageDependencies::Volumes::get_dependencies('qemu', $vm, $cfg);
ok(!(exists $resume->{san}), 'pending volumes are ignored for hibernation resume');
ok((grep { $_ eq $vm->{vmstate} } $resume->{nas}->@*), 'hibernation state is required');

my $ct = {
    rootfs => 'local-lvm:vm-101-disk-0,size=4G',
    mp0 => '/mnt/pve/nas/share,mp=/media',
    mp1 => '/var/lib/custom-share,mp=/data',
    pending => { mp2 => 'nas:101/vm-101-disk-1.raw,mp=/extra', mp3 => 'san:4,mp=/allocated' },
};
my $ct_deps = PVE::StorageDependencies::Volumes::get_dependencies('lxc', $ct, $cfg);
is_deeply($ct_deps, {
    'local-lvm' => ['local-lvm:vm-101-disk-0'],
    nas => ['/mnt/pve/nas/share', 'nas:101/vm-101-disk-1.raw'],
    '@path:/var/lib/custom-share' => ['/var/lib/custom-share'],
    san => [],
    iscsi => ['iscsi:0.0.0.scsi-example'],
}, 'CT discovers rootfs, managed and unmanaged paths, and pending attached or unallocated volumes');

is_deeply(
    [sort keys $cfg->{ids}->%*],
    ['iscsi', 'local-lvm', 'nas', 'san', 'snippets'],
    'discovery leaves native storage configuration untouched',
);

done_testing();
