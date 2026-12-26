package PVE::StorageDependencies::API;

use strict;
use warnings;

use Digest::SHA qw(sha256_hex);
use Errno qw(ENOENT);
use HTTP::Status qw(HTTP_CONFLICT);
use JSON ();
use PVE::Cluster ();
use PVE::Exception qw(raise raise_param_exc raise_perm_exc);
use PVE::INotify ();
use PVE::JSONSchema qw(get_standard_option);
use PVE::RESTHandler ();
use PVE::RPCEnvironment ();
use PVE::Tools ();

my $config_path = '/etc/pve/priv/proxmox-storage-dependencies.json';
my $status_path = '/run/proxmox-storage-dependencies/status.json';
my $history_path = '/var/lib/proxmox-storage-dependencies/history.json';
my $config_limit = 1024 * 1024;
my $status_limit = 16 * 1024 * 1024;
my $json = JSON->new->utf8->canonical->allow_nonref;

my %defaults = (
    enabled => JSON::true,
    stableSeconds => 60,
    intervalSeconds => 10,
    checkTimeout => 5,
    checkVolumes => JSON::true,
    requireQuorum => JSON::true,
    startupDelay => 0,
    maxParallelStarts => 1,
    nvmeIoQueues => 0,
    guestDependencies => {},
);
my %settings = (
    enabled => ['boolean', 'Manage the native Start at boot policy.'],
    stableSeconds => ['integer', 'Required storage stability in seconds.', 0, 86_400],
    intervalSeconds => ['integer', 'Probe interval in seconds.', 1, 3_600],
    checkTimeout => ['integer', 'Probe timeout in seconds.', 1, 120],
    checkVolumes => ['boolean', 'Verify each required volume.'],
    requireQuorum => ['boolean', 'Require cluster quorum before starting guests.'],
    startupDelay => ['integer', 'Extension startup delay in seconds.', 0, 86_400],
    maxParallelStarts => ['integer', 'Maximum number of concurrent guest starts.', 1, 64],
    nvmeIoQueues => ['integer', 'NVMe-oF I/O queues per controller. Zero disables the override.', 0, 65_535],
    guestDependencies => ['string', 'JSON object mapping guest IDs to prerequisite guest IDs.'],
);

sub read_json {
    my ($path, $limit, $fallback) = @_;

    if (!open(my $file, '<:raw', $path)) {
        return $fallback if $! == ENOENT;
        die "could not read '$path': $!\n";
    } else {
        my $size = read($file, my $contents, $limit + 1);
        die "could not read '$path': $!\n" if !defined($size);
        die "'$path' exceeds its size limit\n" if $size > $limit;
        return $json->decode($contents);
    }
}

sub validate_dependencies {
    my ($graph) = @_;
    die "expected a JSON object\n" if ref($graph) ne 'HASH';

    my (%count, %dependents);
    for my $guest (keys %$graph) {
        die "invalid dependent guest ID '$guest'\n" if $guest !~ /\A[1-9][0-9]{2,8}\z/;
        my $requires = $graph->{$guest};
        die "guest $guest must map to an array of guest IDs\n" if ref($requires) ne 'ARRAY';
        my %seen;
        $count{$guest} //= 0;
        for my $dependency (@$requires) {
            die "invalid prerequisite guest ID for guest $guest\n"
                if $json->encode($dependency) !~ /\A[1-9][0-9]{2,8}\z/;
            die "duplicate prerequisite for guest $guest\n" if $seen{$dependency}++;
            die "guest $guest depends on itself\n" if $guest == $dependency;
            $count{$dependency} //= 0;
            $count{$guest}++;
            push @{ $dependents{$dependency} }, $guest;
        }
    }

    my @ready = grep { !$count{$_} } keys %count;
    while (@ready) {
        my $guest = pop @ready;
        delete $count{$guest};
        for my $dependent (@{ $dependents{$guest} // [] }) {
            push @ready, $dependent if --$count{$dependent} == 0;
        }
    }
    die "guest dependencies contain a cycle\n" if %count;
}

sub validate_settings {
    my ($values) = @_;
    die "invalid settings object\n" if ref($values) ne 'HASH';
    for my $field (keys %$values) {
        my $value = $values->{$field};
        my $setting = $settings{$field} // die "unknown setting '$field'\n";
        my ($type, undef, $min, $max) = @$setting;
        if ($field eq 'guestDependencies') {
            validate_dependencies($value);
        } elsif ($type eq 'boolean') {
            die "'$field' must be a JSON boolean\n" if !JSON::is_bool($value);
        } else {
            die "'$field' must be a JSON integer between $min and $max\n"
                if $json->encode($value) !~ /\A[0-9]+\z/ || $value < $min || $value > $max;
        }
    }
}

sub read_config {
    PVE::Cluster::check_cfs_is_mounted();
    my $config = read_json($config_path, $config_limit, {});
    die "invalid Storage Check configuration\n"
        if ref($config) ne 'HASH' || grep { $_ ne 'global' && $_ ne 'nodes' } keys %$config;
    $config->{global} = {} if !exists $config->{global};
    $config->{nodes} = {} if !exists $config->{nodes};
    validate_settings($config->{global});
    die "invalid node settings object\n" if ref($config->{nodes}) ne 'HASH';
    for my $node (keys %{ $config->{nodes} }) {
        PVE::JSONSchema::pve_verify_node_name($node);
        validate_settings($config->{nodes}->{$node});
    }
    return $config;
}

sub node_name {
    my ($node, @privileges) = @_;
    return $node if !defined($node) || $node ne 'localhost';
    my $local = PVE::INotify::nodename();
    my $rpcenv = PVE::RPCEnvironment::get();
    $rpcenv->check_any($rpcenv->get_user(), "/nodes/$local", \@privileges);
    return $local;
}

sub digest {
    my ($config, $node) = @_;
    my $scope = { global => $config->{global} };
    $scope->{node} = $config->{nodes}->{$node} // {} if defined($node);
    return sha256_hex($json->encode($scope));
}

sub has_permission {
    my ($path, $privilege) = @_;
    my $rpcenv = PVE::RPCEnvironment::get();
    return $rpcenv->check($rpcenv->get_user(), $path, [$privilege], 1);
}

sub visible_dependencies {
    my ($graph) = @_;
    my %filtered;
    for my $vmid (keys %$graph) {
        next if !has_permission("/vms/$vmid", 'VM.Audit');
        $filtered{$vmid} = [grep { has_permission("/vms/$_", 'VM.Audit') } @{ $graph->{$vmid} }];
    }
    return \%filtered;
}

sub get_config {
    my ($node) = @_;
    my $config = read_config();
    my %global = (%defaults, %{ $config->{global} });
    my %overrides = defined($node) ? %{ $config->{nodes}->{$node} // {} } : ();
    my %effective = (%global, %overrides);
    my $path = defined($node) ? "/nodes/$node" : '/';
    my $modify = has_permission($path, 'Sys.Modify');
    my $modify_dependencies = $modify && has_permission('/', 'Sys.Modify');
    if (!$modify_dependencies) {
        for my $values (\%global, \%overrides, \%effective) {
            next if !exists $values->{guestDependencies};
            $values->{guestDependencies} = visible_dependencies($values->{guestDependencies});
        }
    }
    return {
        digest => digest($config, $node),
        effective => \%effective,
        global => \%global,
        overrides => \%overrides,
        canModify => $modify ? JSON::true : JSON::false,
        canModifyDependencies => $modify_dependencies ? JSON::true : JSON::false,
    };
}

sub set_config {
    my ($node, $params) = @_;
    my $expected = delete $params->{digest};
    my @delete = PVE::Tools::split_list(delete $params->{delete});
    if (exists($params->{guestDependencies}) || grep { $_ eq 'guestDependencies' } @delete) {
        raise_perm_exc('/, Sys.Modify') if !has_permission('/', 'Sys.Modify');
    }
    for my $field (@delete) {
        raise_param_exc({ delete => "unknown setting '$field'" }) if !exists $settings{$field};
        raise_param_exc({ delete => "cannot set and reset '$field' together" }) if exists $params->{$field};
    }

    for my $field (keys %$params) {
        my $value = $params->{$field};
        if ($field eq 'guestDependencies') {
            eval {
                $value = $json->decode($value);
                validate_dependencies($value);
            };
            raise_param_exc({ $field => "$@" }) if $@;
        } elsif ($settings{$field}->[0] eq 'boolean') {
            $value = $value ? JSON::true : JSON::false;
        } else {
            $value = int($value);
        }
        $params->{$field} = $value;
    }

    PVE::Cluster::cfs_lock_domain('proxmox-storage-dependencies', 10, sub {
        PVE::Cluster::check_cfs_quorum();
        my $config = read_config();
        raise('The configuration changed. Reload it before saving.', code => HTTP_CONFLICT)
            if $expected ne digest($config, $node);

        my $target = defined($node) ? ($config->{nodes}->{$node} //= {}) : $config->{global};
        for my $field (keys %$params) {
            $target->{$field} = $params->{$field};
        }
        delete @$target{@delete};
        delete $config->{nodes}->{$node} if defined($node) && !%$target;
        my $contents = $json->encode($config) . "\n";
        raise_param_exc({ guestDependencies => 'The configuration exceeds the pmxcfs size limit.' })
            if length($contents) > $config_limit;
        PVE::Tools::file_set_contents($config_path, $contents, 0600);
    });
    die $@ if $@;
    return;
}

sub status {
    my ($node) = @_;
    my $raw = read_json($status_path, $status_limit, undef);
    my $events = read_json($history_path, $status_limit, []);
    my $rpcenv = PVE::RPCEnvironment::get();
    my $user = $rpcenv->get_user();
    my $details = $rpcenv->check($user, "/nodes/$node", ['Sys.Syslog'], 1);
    my $root = $user eq 'root@pam';
    my (%guest_acl, %storage_acl, %guest_diagnostics);
    my $visible_guest = sub {
        my ($id) = @_;
        return $guest_acl{$id} //= !!$rpcenv->check($user, "/vms/$id", ['VM.Audit'], 1);
    };
    my $visible_storage = sub {
        my ($id) = @_;
        return 0 if $id =~ /^\@path:/;
        return $storage_acl{$id} //= !!$rpcenv->check($user, "/storage/$id", ['Datastore.Audit'], 1);
    };

    my $snapshot;
    if ($raw && $raw->{node} eq $node) {
        $snapshot = { map { $_ => $raw->{$_} } qw(node updatedAt enabled armed quorate) };
        if ($raw->{error}) {
            $snapshot->{error} = $root ? $raw->{error} : 'See the node journal for scheduler diagnostics.';
        }
        $snapshot->{storages} = [];
        for my $storage (@{ $raw->{storages} // [] }) {
            next if !$visible_storage->($storage->{id});
            my $entry = { map { $_ => $storage->{$_} } qw(id type available stable stableFor) };
            $entry->{reason} = $storage->{reason} if $details;
            push @{ $snapshot->{storages} }, $entry;
        }
        $snapshot->{guests} = [];
        for my $guest (@{ $raw->{guests} // [] }) {
            my $vmid = $guest->{vmid};
            next if !$visible_guest->($vmid);
            my $entry = { map { $_ => $guest->{$_} } qw(vmid type name onboot ha status waitingSeconds) };
            my @storages = @{ $guest->{storages} // [] };
            my @prerequisites = @{ $guest->{dependencies} // [] };
            $entry->{storages} = [grep { $visible_storage->($_) } @storages];
            $entry->{dependencies} = [grep { $visible_guest->($_) } @prerequisites];
            $entry->{hostPathDependencies} = scalar(grep { /^\@path:/ } @storages);
            my $full_visibility = @storages == @{ $entry->{storages} }
                && @prerequisites == @{ $entry->{dependencies} };
            $guest_diagnostics{$vmid} = $root || ($details && $full_visibility);
            $entry->{reason} = $guest->{reason} if $guest_diagnostics{$vmid};
            push @{ $snapshot->{guests} }, $entry;
        }
    }

    my @history;
    for my $event (@$events) {
        my $vmid = $event->{vmid};
        next if defined($vmid) ? !$visible_guest->($vmid) : !$root;
        my $entry = { map { $_ => $event->{$_} } qw(timestamp vmid type event) };
        if ($root || (defined($vmid) && $guest_diagnostics{$vmid})) {
            @$entry{qw(reason upid)} = @$event{qw(reason upid)};
        }
        push @history, $entry;
    }

    return { snapshot => $snapshot, history => \@history };
}

sub register_settings {
    my ($class, $node_scope) = @_;
    my $path = $node_scope ? '/nodes/{node}' : '/';
    my $route = $node_scope ? 'config' : '';
    my %node = $node_scope ? (node => get_standard_option('pve-node')) : ();
    my %routing = $node_scope ? (proxyto => 'node') : ();
    my %options = (
        digest => {
            type => 'string', pattern => '[0-9a-f]{64}',
            description => 'Digest from the configuration read before this update.',
        },
        delete => {
            type => 'string', format => 'pve-configid-list', optional => 1,
            description => 'Reset these settings to inherited values.',
        },
    );
    for my $field (keys %settings) {
        my ($type, $description, $minimum, $maximum) = @{ $settings{$field} };
        my $schema = { type => $type, description => $description, optional => 1 };
        if ($type eq 'integer') {
            $schema->{minimum} = $minimum;
            $schema->{maximum} = $maximum;
        } elsif ($type eq 'string') {
            $schema->{maxLength} = 256 * 1024;
        }
        $options{$field} = $schema;
    }
    $class->register_method({
        name => 'get_settings', path => $route, method => 'GET', protected => 1, %routing,
        description => 'Read Storage Check settings.',
        permissions => { check => ['or', ['perm', $path, ['Sys.Audit']], ['perm', $path, ['Sys.Modify']]] },
        parameters => { additionalProperties => 0, properties => \%node },
        returns => { type => 'object', properties => {
            digest => { type => 'string' },
            effective => { type => 'object', additionalProperties => 1 },
            global => { type => 'object', additionalProperties => 1 },
            overrides => { type => 'object', additionalProperties => 1 },
            canModify => { type => 'boolean' },
            canModifyDependencies => { type => 'boolean' },
        } },
        code => sub { get_config(node_name($_[0]->{node}, 'Sys.Audit', 'Sys.Modify')) },
    });
    $class->register_method({
        name => 'update_settings', path => $route, method => 'PUT', protected => 1, %routing,
        description => 'Update Storage Check settings.',
        permissions => { check => ['perm', $path, ['Sys.Modify']] },
        parameters => { additionalProperties => 0, properties => { %node, %options } },
        returns => { type => 'null' },
        code => sub {
            my %params = %{ $_[0] };
            set_config(node_name(delete($params{node}), 'Sys.Modify'), \%params);
        },
    });
}

our $mounted;
sub mount {
    return if $mounted;
    my $datacenter = 'PVE::StorageDependencies::API::Datacenter';
    my $node = 'PVE::StorageDependencies::API::Node';
    register_settings($datacenter, 0);
    register_settings($node, 1);
    $node->register_method({
        name => 'get_status', path => 'status', method => 'GET', protected => 1, proxyto => 'node',
        description => 'Read the local startup queue, storage status and recent events.',
        permissions => { check => ['perm', '/nodes/{node}', ['Sys.Audit']] },
        parameters => { additionalProperties => 0, properties => { node => get_standard_option('pve-node') } },
        returns => { type => 'object', properties => {
            snapshot => { type => ['object', 'null'], additionalProperties => 1 },
            history => { type => 'array', items => { type => 'object', additionalProperties => 1 } },
        } },
        code => sub { status(node_name($_[0]->{node}, 'Sys.Audit')) },
    });
    PVE::API2::Cluster->register_method({ subclass => $datacenter, path => 'storage-dependencies' });
    PVE::API2::Nodes::Nodeinfo->register_method({ subclass => $node, path => 'storage-dependencies' });
    $mounted = 1;
}

package PVE::StorageDependencies::API::Datacenter;
use base qw(PVE::RESTHandler);

package PVE::StorageDependencies::API::Node;
use base qw(PVE::RESTHandler);

1;
