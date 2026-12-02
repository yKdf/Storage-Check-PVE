package PVE::StorageDependencies::Volumes;

use strict;
use warnings;

use JSON::PP ();
use PVE::INotify;
use PVE::JSONSchema;
use PVE::Storage;

my %local_type = map { $_ => 1 } qw(dir lvm lvmthin zfspool btrfs);

sub mount_types {
    my %mounts;
    open(my $mountinfo, '<', '/proc/self/mountinfo') or die "cannot read mount information: $!\n";
    while (my $line = <$mountinfo>) {
        my ($before, $after) = split / - /, $line, 2;
        next if !defined($after);
        my $mount = (split / /, $before)[4];
        next if !defined($mount);
        $mount =~ s/\\([0-7]{3})/chr(oct($1))/ge;
        $mounts{$mount} = (split / /, $after)[0];
    }
    close($mountinfo);
    return \%mounts;
}

sub containing_path {
    my ($path, $candidates) = @_;
    return if $path =~ m{(?:^|/)\.\.(?:/|$)};
    $path = '/' . join '/', grep { length($_) && $_ ne '.' } split '/', $path;
    for my $candidate (sort { length($b) <=> length($a) || $a cmp $b } keys %$candidates) {
        return $candidate if $candidate eq '/' || $path eq $candidate || index($path, "$candidate/") == 0;
    }
    return;
}

sub path_is_remote {
    my ($path, $mounts) = @_;
    my $mount = containing_path($path, $mounts);
    my $type = defined($mount) ? $mounts->{$mount} : '';
    return $type =~ /^(?:nfs[234]?|cifs|smb[23]?|ceph|fuse(?:\..*)?|glusterfs|9p|autofs|afs|lustre)$/;
}

sub storage_inventory {
    my ($node, $cfg) = @_;
    $cfg //= PVE::Storage::config();
    $node //= PVE::INotify::nodename();
    my $mounts = mount_types();
    my %inventory;
    foreach my $id (sort keys $cfg->{ids}->%*) {
        my $entry = PVE::Storage::storage_check_node($cfg, $id, $node, 1);
        next if !$entry;
        my $mount_guard = defined($entry->{is_mountpoint})
            && (PVE::JSONSchema::parse_boolean($entry->{is_mountpoint}) // 1);
        my $remote = !$local_type{$entry->{type}} || $entry->{shared} || $entry->{base}
            || $mount_guard
            || ($entry->{path} && path_is_remote($entry->{path}, $mounts));
        $inventory{$id} = {
            type => $entry->{type},
            remote => $remote ? JSON::PP::true : JSON::PP::false,
        };
    }
    return \%inventory;
}

sub get_dependencies {
    my ($type, $config, $cfg) = @_;
    die "unsupported guest type '$type'\n" if $type ne 'qemu' && $type ne 'lxc';
    $cfg //= PVE::Storage::config();
    my $node = PVE::INotify::nodename();
    my %storage_paths;
    foreach my $id (sort keys $cfg->{ids}->%*) {
        my $entry = PVE::Storage::storage_check_node($cfg, $id, $node, 1);
        next if !$entry || !$entry->{path};
        my $path = $entry->{path};
        $path =~ s{/+$}{} if length($path) > 1;
        $storage_paths{$path} //= $id;
    }

    my (%volumes, %expanded);
    my $add_volume = sub {
        my ($volume, $allocates_on_boot) = @_;
        while (defined($volume) && $volume ne 'none' && $volume ne 'cdrom') {
            my $id;
            if ($volume =~ m{^/}) {
                my $root = containing_path($volume, \%storage_paths);
                $id = defined($root) ? $storage_paths{$root} : "\@path:$volume";
            } else {
                $id = PVE::Storage::parse_volume_id($volume);
            }
            $volumes{$id} //= {};
            $volumes{$id}->{$volume} = 1 if !$allocates_on_boot;
            last if $expanded{$id}++;
            my $entry = $cfg->{ids}->{$id} // {};
            $volume = $entry->{base};
            $allocates_on_boot = 0;
        }
    };

    my $class;
    if ($type eq 'qemu') {
        require PVE::QemuConfig;
        require PVE::QemuServer::Drive;
        $class = 'PVE::QemuConfig';
    } else {
        require PVE::LXC::Config;
        $class = 'PVE::LXC::Config';
    }
    my @sections = ($config);
    my $resume = $type eq 'qemu' && (defined($config->{vmstate}) || ($config->{lock} // '') eq 'suspended');
    push @sections, $config->{pending} if !$resume && ref($config->{pending}) eq 'HASH';

    my @volume_keys = $class->valid_volume_keys();
    push @volume_keys, 'vmstate' if $type eq 'qemu';
    my $volume_key = $class->volid_key();
    my $cloudinit = 0;
    foreach my $section (@sections) {
        foreach my $key (@volume_keys) {
            next if !defined($section->{$key});
            my $parsed = $class->parse_volume($key, $section->{$key});
            my $volume = $parsed->{$volume_key};
            my $allocates_on_boot = $type eq 'lxc' && $section != $config && $key =~ /^mp\d+$/
                && defined($volume) && $volume =~ /\A[^:\/\s]+:\d+(?:\.\d+)?\z/;
            $add_volume->($volume, $allocates_on_boot);
            $cloudinit ||= PVE::QemuServer::Drive::drive_is_cloudinit($parsed) if $type eq 'qemu' && defined($volume);
        }
        $add_volume->($section->{hookscript});
        if ($type eq 'lxc') {
            foreach my $key (grep { /^dev\d+$/ } keys %$section) {
                my $device = $class->parse_device($section->{$key});
                $add_volume->($device->{path});
            }
        }
    }
    if ($cloudinit) {
        foreach my $section (@sections) {
            next if !defined($section->{cicustom});
            my $files = PVE::JSONSchema::parse_property_string('pve-qm-cicustom', $section->{cicustom});
            $add_volume->($_) for values %$files;
        }
    }
    return { map { $_ => [sort keys $volumes{$_}->%*] } sort keys %volumes };
}

1;
