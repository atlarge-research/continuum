#!/usr/bin/env python3
"""Owned guest replay lifecycle, adapted from Continuum sibling 543b23fb5bd1.

This file is staged intact on admitted guests and uses only Python 3.8+ stdlib.
Providers supply layout and input identities; discovery and transport stay outside it.
"""

import argparse
import base64
import fcntl
import gzip
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import resource
import select
import shlex
import signal
import stat
import subprocess
import sys
import time
from uuid import UUID


RUNTIME_ROOT = Path('/run/continuum-replay')
BUILD_ROOT = Path('/home/mahimahi')
BINARY = Path('/usr/local/bin/mm-link')
OUTER, INNER = '10.0.0.1', '10.0.0.2'
TABLE, PRIORITY = '200', '20000'
_INTERFACE = re.compile(r'[a-zA-Z0-9_.-]{1,15}\Z')
_SHA = re.compile(r'[0-9a-f]{64}\Z')
VALIDATION_CAP = 8 * 1024 * 1024
TCPDUMP = Path('/usr/sbin/tcpdump')


def run(command, check=True):
    """Run bounded native argv without a shell."""
    result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
    if check and result.returncode:
        raise subprocess.CalledProcessError(
            result.returncode, command, result.stdout, result.stderr)
    return result


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate replay field: '+key)
        result[key] = value
    return result


def _json(raw):
    return json.loads(raw, object_pairs_hook=_unique)


def _address(value):
    address = ipaddress.IPv4Address(value)
    if (str(address) != value or address.is_unspecified or address.is_loopback
        or address.is_multicast or int(address) == 2**32-1):
        raise ValueError('expected a canonical unicast address')
    return value


def _protected_file(path, owner=0, modes=(0o600, 0o644)):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) not in modes):
        raise RuntimeError('unprotected replay file: '+str(path))
    return info


def _private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700):
        raise RuntimeError('unprotected replay directory: '+str(path))


def validate_trace(path, expected):
    """Verify exact trace bytes and nondecreasing integer packet-opportunity timestamps."""
    digest, previous, count = hashlib.sha256(), -1, 0
    if not stat.S_ISREG(Path(path).lstat().st_mode):
        raise ValueError('trace must be a regular file')
    with Path(path).open('rb') as stream:
        for line in stream:
            digest.update(line)
            text = line.strip()
            if not text or not all(48 <= byte <= 57 for byte in text):
                raise ValueError('trace contains a non-integer timestamp')
            value = int(text)
            if value < previous:
                raise ValueError('trace timestamps decrease')
            previous, count = value, count+1
    if not count or previous <= 0 or 'sha256:'+digest.hexdigest() != expected:
        raise ValueError('trace bytes or positive-duration schedule differ from admission')
    return {'path': str(path), 'sha256': expected, 'packets': count, 'duration_ms': previous}


class Replay:  # pylint: disable=too-many-public-methods
    """One admitted invocation on one guest; no provider or address allocation logic."""

    def __init__(self, spec):
        required = {'invocation_id', 'address', 'interface', 'targets',
                    'management_destinations', 'traces', 'expected_build_recipe'}
        if (not isinstance(spec, dict) or set(spec) - {'validation'} != required
            or ('validation' in spec and not isinstance(spec['validation'], bool))):
            raise ValueError('incomplete or unexpected replay specification')
        if not isinstance(spec['invocation_id'], str) or not isinstance(spec['address'], str):
            raise ValueError('replay invocation and guest address must be strings')
        identifier = UUID(spec['invocation_id'])
        if str(identifier) != spec['invocation_id']:
            raise ValueError('replay invocation must be a canonical UUID')
        self.address = ipaddress.IPv4Interface(spec['address'])
        _address(str(self.address.ip))
        if (str(self.address) != spec['address'] or
            any(ipaddress.IPv4Address(value) in self.address.network for value in (INNER, OUTER))):
            raise ValueError('guest prefix conflicts with replay namespace addresses')
        self.interface = spec['interface']
        if not isinstance(self.interface, str) or not _INTERFACE.fullmatch(self.interface):
            raise ValueError('invalid replay physical interface')
        if not isinstance(spec['targets'], list) or not spec['targets']:
            raise ValueError('replay requires explicit target routes')
        self.targets = {}
        for target in spec['targets']:
            if not isinstance(target, dict) or set(target) != {'address', 'gateway'}:
                raise ValueError('target requires address and optional gateway value')
            address = _address(target['address'])
            gateway = target['gateway']
            if address in self.targets or address in (str(self.address.ip), INNER, OUTER):
                raise ValueError('duplicate or invalid replay target')
            if gateway is not None:
                _address(gateway)
                if (ipaddress.IPv4Address(gateway) not in self.address.network
                    or gateway == str(self.address.ip)):
                    raise ValueError('gateway must be admitted on the physical guest prefix')
            elif ipaddress.IPv4Address(address) not in self.address.network:
                raise ValueError('off-link replay target requires its physical gateway')
            self.targets[address] = gateway
        management = spec['management_destinations']
        if (not isinstance(management, list) or not management
            or not all(isinstance(value, str) for value in management)
            or len(set(management)) != len(management)):
            raise ValueError('replay requires distinct explicit management destinations')
        for value in management:
            _address(value)
            if value in self.targets or value in (INNER, OUTER, str(self.address.ip)):
                raise ValueError('target and management bypass destinations must be disjoint')
        traces = spec['traces']
        if not isinstance(traces, dict) or set(traces) != {'uplink', 'downlink'}:
            raise ValueError('replay requires both directional trace identities')
        for item in traces.values():
            if not isinstance(item, dict) or set(item) != {'path', 'sha256'}:
                raise ValueError('staged trace requires a path and sha256')
            if (not isinstance(item['path'], str) or not Path(item['path']).is_absolute()
                or '\x00' in item['path'] or not isinstance(item['sha256'], str)
                or not re.fullmatch(r'sha256:[0-9a-f]{64}', item['sha256'])):
                raise ValueError('invalid staged guest trace identity')
        recipe = spec['expected_build_recipe']
        if not isinstance(recipe, dict) or set(recipe) != {
            'source_revision', 'patch_sha256', 'role_sha256', 'compiler_environment'}:
            raise ValueError('incomplete expected replay build recipe')
        if (not isinstance(recipe['source_revision'], str)
            or not re.fullmatch(r'[0-9a-f]{40}', recipe['source_revision'])
            or any(not isinstance(recipe[key], str) or not _SHA.fullmatch(recipe[key])
                   for key in ('patch_sha256', 'role_sha256'))
            or not isinstance(recipe['compiler_environment'], dict)):
            raise ValueError('invalid replay source/patch/recipe identity')
        if (set(recipe['compiler_environment']) != {'CC', 'CXX'}
            or any(not isinstance(value, str) or not Path(value).is_absolute()
                   for value in recipe['compiler_environment'].values())):
            raise ValueError('invalid expected replay build recipe')
        self.spec = _json(json.dumps(spec, sort_keys=True))
        self.invocation_id = str(identifier)
        self.digest = hashlib.sha256(json.dumps(
            self.spec, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        self.directory = RUNTIME_ROOT/identifier.hex
        self.state_path = self.directory/'state.json'
        self.ready_path = self.directory/'namespace-ready'
        self.unit = 'continuum-replay-'+identifier.hex+'.service'
        self.comment = 'continuum-replay-'+identifier.hex
        self.description = 'ContinuumReplay '+self.invocation_id+' '+self.digest
        self.observations = []
        self.validation = spec.get('validation', False)
        self.queue_directory = Path('/tmp')/('continuum-replay-'+identifier.hex+'-queue')
        self.capture_directory = Path('/tmp')/('continuum-replay-'+identifier.hex+'-capture')

    def command(self, argv, check=True):
        """Retain raw native successes and failures for the coordinator's evidence packet."""
        try:
            result = run(argv, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            self.observations.append({'argv': argv, 'returncode': None, 'stdout': '',
                                      'stderr': type(error).__name__+': '+str(error)})
            raise
        self.observations.append({'argv': argv, 'returncode': result.returncode,
                                  'stdout': result.stdout, 'stderr': result.stderr})
        if check and result.returncode:
            raise subprocess.CalledProcessError(result.returncode, argv,
                                                result.stdout, result.stderr)
        return result

    def read_json(self, argv):
        """Decode one native response while keeping its raw command record."""
        return _json(self.command(argv).stdout)

    def initial_state(self):
        """Create the ownership journal before any replay mutation."""
        return {'invocation_id': self.invocation_id, 'spec_sha256': self.digest,
                'undo': [], 'service_started': False}

    def save_state(self, state):
        """Write ownership before mutations; failed writes cannot authorize another add."""
        _private_directory(self.directory)
        temporary = self.directory/'state.tmp'
        descriptor = os.open(str(temporary), os.O_CREAT | os.O_TRUNC | os.O_WRONLY |
                             os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, 'w') as stream:
            info = os.fstat(stream.fileno())
            if info.st_uid != os.geteuid() or info.st_nlink != 1 or not stat.S_ISREG(info.st_mode):
                raise RuntimeError('unsafe replay state temporary file')
            os.fchmod(stream.fileno(), 0o600)
            json.dump(state, stream, sort_keys=True)
        temporary.replace(self.state_path)

    def load_state(self):
        """Trust only this invocation's protected finite inverse journal."""
        _protected_file(self.state_path, owner=os.geteuid(), modes=(0o600,))
        state = _json(self.state_path.read_text())
        if not isinstance(state, dict):
            raise RuntimeError('replay state must be an owned object journal')
        if (state.get('invocation_id') != self.invocation_id
            or state.get('spec_sha256') != self.digest or not isinstance(state.get('undo'), list)):
            raise RuntimeError('replay state ownership differs')
        if state['undo']:
            allowed = [undo for _add, undo in self.routing_commands(state.get('tun', ''))]
            remaining = iter(allowed)
            for command in state['undo']:
                if not any(command == candidate for candidate in remaining):
                    raise RuntimeError('replay state contains a foreign inverse operation')
        return state

    def check_build(self):
        """Bind protected installed metadata to the actual privileged replay binary."""
        parent = BUILD_ROOT.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0
            or stat.S_IMODE(parent.st_mode) & 0o022):
            raise RuntimeError('unprotected replay build directory: uid='+str(parent.st_uid)
                               +', mode='+format(stat.S_IMODE(parent.st_mode), '04o'))
        marker = BUILD_ROOT/'.continuum-build-identity.json'
        _protected_file(marker)
        _protected_file(BINARY, modes=(0o4755,))
        identity = _json(marker.read_text())
        if (identity.get('recipe') != self.spec['expected_build_recipe']
            or identity.get('binary_sha256') != hashlib.sha256(BINARY.read_bytes()).hexdigest()):
            raise RuntimeError('replay build recipe or native binary differs')
        return identity

    def service_properties(self):
        """Read selected native systemd ownership and process fields."""
        result = self.command(['systemctl', 'show', self.unit, '--property=LoadState',
                               '--property=ActiveState', '--property=MainPID',
                               '--property=ControlPID', '--property=Description'], check=False)
        fields = []
        for line in result.stdout.splitlines():
            key, separator, value = line.partition('=')
            if not separator:
                raise RuntimeError('malformed replay unit properties')
            fields.append((key, value))
        values = _unique(fields)
        if values.get('LoadState') == 'not-found':
            return values
        required = {'LoadState', 'ActiveState', 'MainPID', 'ControlPID', 'Description'}
        if result.returncode or set(values) != required:
            raise RuntimeError('could not inspect replay service')
        return values

    def owned_service(self, properties):
        """Distinguish absence from this exact unit and a foreign replacement."""
        if properties.get('LoadState') == 'not-found':
            return False
        if properties.get('Description') != self.description:
            raise RuntimeError('foreign replay service ownership; refusing shutdown')
        return True

    def route(self, destination, *extra):
        """Read one route without discovering addresses or allocating resources."""
        rows = self.read_json(['ip', '-j', '-4', 'route', 'get', destination, *extra])
        if not isinstance(rows, list) or len(rows) != 1:
            raise RuntimeError('expected one guest route')
        return rows[0]

    @staticmethod
    def route_fields(route):
        """Compare semantic bypass fields, excluding native cache and caller counters."""
        return {key: route.get(key) for key in ('dev', 'gateway', 'prefsrc')}

    def preflight(self):
        """Inspect original physical reachability before TUN target routes exist."""
        addresses = self.read_json(['ip', '-j', '-4', 'address', 'show'])
        if not any(link['ifname'] == self.interface and item['local'] == str(self.address.ip)
                   and item['prefixlen'] == self.address.network.prefixlen
                   for link in addresses for item in link.get('addr_info', [])):
            raise RuntimeError('guest address/interface/prefix differs from admission')
        if any(item['local'] in (INNER, OUTER) for link in addresses
               for item in link.get('addr_info', [])):
            raise RuntimeError('replay namespace addresses are occupied')
        routes = self.read_json(['ip', '-N', '-j', '-4', 'route', 'show', 'table', 'all'])
        for route in routes:
            destination = route.get('dst', 'default')
            if str(route.get('table')) == TABLE:
                raise RuntimeError('replay policy table is occupied')
            if destination != 'default':
                network = ipaddress.IPv4Network(destination, strict=False)
                if any(ipaddress.IPv4Address(value) in network for value in (INNER, OUTER)):
                    raise RuntimeError('existing routes cover replay namespace addresses')
                if network.prefixlen == 32 and str(network.network_address) in self.targets:
                    raise RuntimeError('a replay target already has a host route')
        rules = self.read_json(['ip', '-N', '-j', '-4', 'rule', 'show'])
        if any(str(row.get('table')) == TABLE or str(row.get('priority')) == PRIORITY
               for row in rules):
            raise RuntimeError('replay policy table or priority is occupied')
        if self.command(['sysctl', '-n', 'net.ipv4.ip_forward']).stdout.strip() != '1':
            raise RuntimeError('IPv4 forwarding is disabled')
        filters = [int(self.command(['sysctl', '-n', 'net.ipv4.conf.'+name+'.rp_filter']).stdout)
                   for name in ('all', self.interface)]
        if max(filters) == 1:
            raise RuntimeError('strict reverse-path filtering conflicts with replay')
        for table in ('nat', 'filter'):
            if 'continuum-replay-' in self.command(['iptables', '-t', table, '-S']).stdout:
                raise RuntimeError('another replay rule is present')
        targets = {}
        for target, gateway in self.targets.items():
            observed = self.route(target)
            if (observed.get('dev') != self.interface or observed.get('gateway') != gateway
                or observed.get('prefsrc') != str(self.address.ip)):
                raise RuntimeError('physical target route differs from admission')
            targets[target] = observed
        management = {address: self.route(address)
                      for address in self.spec['management_destinations']}
        if any(row.get('gateway') == INNER for row in management.values()):
            raise RuntimeError('management already routes through replay')
        return {'physical_routes': targets, 'management_routes': management}

    def routing_commands(self, tun):
        """Preserve the recovered exact add/inverse pairs with admitted physical routes."""
        if not isinstance(tun, str) or not _INTERFACE.fullmatch(tun) or tun == self.interface:
            raise ValueError('invalid replay TUN interface')
        additions = [['ip', 'route', 'add', str(self.address.network), 'dev', self.interface,
                      'table', TABLE]]
        for target, gateway in self.targets.items():
            route = ['ip', 'route', 'add', target+'/32']
            if gateway is not None:
                route += ['via', gateway]
            additions.append(route+['dev', self.interface, 'table', TABLE])
        additions.append(['ip', 'rule', 'add', 'priority', PRIORITY,
                          'from', INNER+'/32', 'table', TABLE])
        for target in self.targets:
            for incoming, outgoing, source, destination in (
                (self.interface, tun, target, INNER), (tun, self.interface, INNER, target),
            ):
                additions.append(['iptables', '-w', '-I', 'FORWARD', '-i', incoming,
                                  '-o', outgoing, '-s', source, '-d', destination,
                                  '-m', 'comment', '--comment', self.comment, '-j', 'ACCEPT'])
            for chain, match, action in (
                ('PREROUTING', ['-i', self.interface, '-s', target, '-d', str(self.address.ip)],
                 ['DNAT', '--to-destination', INNER]),
                ('POSTROUTING', ['-s', str(self.address.ip), '-d', target, '-o', tun],
                 ['MASQUERADE']),
                ('POSTROUTING', ['-s', INNER, '-d', target, '-o', self.interface],
                 ['MASQUERADE']),
            ):
                additions.append(['iptables', '-w', '-t', 'nat', '-A', chain, *match,
                                  '-m', 'comment', '--comment', self.comment, '-j', *action])
        additions.extend(['ip', 'route', 'add', target+'/32', 'via', INNER]
                         for target in self.targets)
        return [(command, [('del' if word == 'add' else word) if command[0] == 'ip'
                           else ('-D' if word in ('-A', '-I') else word) for word in command])
                for command in additions]

    def undo_routing(self, state):
        """Attempt every inverse in reverse order and retain failures for recovery."""
        failed = []
        for command in reversed(state['undo']):
            try:
                result = self.command(command, check=False)
                absent = any(text in result.stderr for text in (
                    'No such process', 'No such file or directory',
                    'Bad rule (does a matching rule exist'))
                if result.returncode and not absent:
                    failed.insert(0, command)
            except (OSError, subprocess.SubprocessError):
                failed.insert(0, command)
        state['undo'] = failed
        self.save_state(state)
        return failed

    def apply_routing(self, pairs, state):
        """Journal before each add; a rejected add cannot acquire another owner's object."""
        try:
            for command, inverse in pairs:
                state['undo'].append(inverse)
                self.save_state(state)
                try:
                    self.command(command)
                except subprocess.CalledProcessError as error:
                    if error.returncode > 0:
                        state['undo'].pop()
                        self.save_state(state)
                    raise
        except BaseException:
            self.undo_routing(state)
            raise

    def _tun_identity(self, interface, address):
        """Bind a temporary TUN to its namespace, index and admitted IPv4 endpoint."""
        # Closed native identities exclude bool, which is an int subclass in Python.
        # pylint: disable=too-many-boolean-expressions,unidiomatic-typecheck
        links = self.read_json(['ip', '-j', '-d', 'link', 'show', 'dev', interface])
        addresses = self.read_json(['ip', '-j', '-4', 'address', 'show', 'dev', interface])
        if (len(links) != 1 or len(addresses) != 1
            or links[0].get('ifname') != interface
            or type(links[0].get('ifindex')) is not int or links[0]['ifindex'] <= 0
            or links[0].get('linkinfo', {}).get('info_kind') != 'tun'
            or addresses[0].get('ifindex') != links[0]['ifindex']
            or addresses[0].get('ifname') != interface
            or [item['local'] for item in addresses[0].get('addr_info', [])] != [address]):
            raise RuntimeError('owned replay TUN identity differs')
        identity = {'name': interface, 'ifindex': links[0]['ifindex'], 'address': address,
                    'netns_inode': os.stat('/proc/self/ns/net').st_ino,
                    'main_netns_inode': os.stat('/proc/1/ns/net').st_ino}
        if (identity['netns_inode'] != identity['main_netns_inode']) != (address == INNER):
            raise RuntimeError('owned replay TUN namespace differs')
        return identity

    def _configure_router_discovery(self, interface, address):
        """Configure kernel Router Discovery only on this invocation's IPv4 TUNs."""
        if (not isinstance(interface, str) or not _INTERFACE.fullmatch(interface)
            or interface == self.interface or address not in (INNER, OUTER)
            or (interface == 'ingress') != (address == INNER)):
            raise ValueError('invalid owned replay TUN for Router Discovery')
        offset = len(self.observations)
        identity = self._tun_identity(interface, address)
        keys = ('router_solicitations', 'accept_ra')
        def read():
            return {key: int(self.command(
                ['sysctl', '-n', 'net.ipv6.conf.'+interface+'.'+key]).stdout.strip())
                    for key in keys}
        before = read()
        if (not -1 <= before['router_solicitations'] <= 2147483647
            or before['accept_ra'] not in (0, 1, 2)):
            raise RuntimeError('invalid native Router Discovery values')
        for key in keys:
            self.command(['sysctl', '-w', 'net.ipv6.conf.'+interface+'.'+key+'=0'])
        after = read()
        if after != dict.fromkeys(keys, 0) or self._tun_identity(interface, address) != identity:
            raise RuntimeError('owned replay TUN Router Discovery readback differs')
        return {'interface': identity, 'kernel_release': os.uname().release,
                'before': before, 'after': after, 'observations': self.observations[offset:]}

    def _namespace_readiness(self):
        """Read the bounded, root-private callback receipt without adopting unknown fields."""
        # A closed receipt rejects bool-as-int and malformed fields before adoption.
        # pylint: disable=too-many-boolean-expressions,unidiomatic-typecheck
        _protected_file(self.ready_path, owner=os.geteuid(), modes=(0o600,))
        with self.ready_path.open('rb') as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise RuntimeError('namespace readiness exceeds its bound')
        receipt = _json(raw)
        if (not isinstance(receipt, dict)
            or set(receipt) != {'spec_sha256', 'router_discovery'}
            or receipt['spec_sha256'] != self.digest):
            raise RuntimeError('namespace readiness belongs to another specification')
        record = receipt['router_discovery']
        if (not isinstance(record, dict) or set(record) != {
                'interface', 'kernel_release', 'before', 'after', 'observations'}):
            raise RuntimeError('namespace readiness lacks Router Discovery readbacks')
        identity, before, after = record['interface'], record['before'], record['after']
        if (not isinstance(identity, dict) or set(identity) != {
                'name', 'ifindex', 'address', 'netns_inode', 'main_netns_inode'}
            or identity['name'] != 'ingress' or identity['address'] != INNER
            or any(type(identity[key]) is not int or identity[key] <= 0
                   for key in ('ifindex', 'netns_inode', 'main_netns_inode'))
            or identity['netns_inode'] == identity['main_netns_inode']
            or identity['main_netns_inode'] != os.stat('/proc/1/ns/net').st_ino
            or not isinstance(record['kernel_release'], str)
            or not 0 < len(record['kernel_release']) <= 256
            or not isinstance(before, dict)
            or set(before) != {'router_solicitations', 'accept_ra'}
            or any(type(value) is not int for value in before.values())
            or not -1 <= before['router_solicitations'] <= 2147483647
            or before['accept_ra'] not in (0, 1, 2)
            or not isinstance(after, dict) or after != dict.fromkeys(before, 0)
            or any(type(value) is not int for value in after.values())
            or not isinstance(record['observations'], list)
            or len(record['observations']) > 16):
            raise RuntimeError('namespace readiness Router Discovery identity/readbacks differ')
        for row in record['observations']:
            if (not isinstance(row, dict) or set(row) != {'argv', 'returncode', 'stdout', 'stderr'}
                or not isinstance(row['argv'], list) or not row['argv']
                or any(not isinstance(arg, str) for arg in row['argv'])
                or type(row['returncode']) is not int or row['returncode'] != 0
                or any(not isinstance(row[key], str) for key in ('stdout', 'stderr'))):
                raise RuntimeError('namespace readiness raw observation differs')
        return record

    def wait_ready(self, timeout=20):
        """Require the owned active unit and invocation-bound namespace stamp."""
        deadline = time.monotonic()+timeout
        while time.monotonic() < deadline:
            properties = self.service_properties()
            if (not self.owned_service(properties)
                or properties.get('ActiveState') not in ('active', 'activating')):
                raise RuntimeError('replay service exited before namespace readiness')
            if properties.get('ActiveState') == 'active' and self.ready_path.exists():
                return self._namespace_readiness()
            time.sleep(0.1)
        raise RuntimeError('replay namespace readiness timed out')

    def check(self, state=None):
        """Verify effective routing against retained physical facts, not a new TUN discovery."""
        state = self.load_state() if state is None else state
        self.check_build()
        self.wait_ready(timeout=1)
        properties = self.service_properties()
        if properties.get('ActiveState') != 'active' or int(properties.get('MainPID', '0')) <= 0:
            raise RuntimeError('replay service has no active main process')
        for inverse in state['undo']:
            if inverse[0] == 'iptables':
                self.command(['-C' if word == '-D' else word for word in inverse])
        rules = self.read_json(['ip', '-N', '-j', '-4', 'rule', 'show'])
        selected = [row for row in rules if str(row.get('priority')) == PRIORITY]
        if (len(selected) != 1 or str(selected[0].get('table')) != TABLE
            or ipaddress.IPv4Network(selected[0].get('src', '0.0.0.0/0')) !=
               ipaddress.IPv4Network(INNER+'/32')):
            raise RuntimeError('replay source policy rule differs')
        table = self.read_json(['ip', '-N', '-j', '-4', 'route', 'show', 'table', TABLE])
        expected = {(str(self.address.network), self.interface, None)} | {
            (target+'/32', self.interface, gateway) for target, gateway in self.targets.items()}
        observed = {(str(ipaddress.IPv4Network(row['dst'], strict=False)),
                     row.get('dev'), row.get('gateway')) for row in table}
        if observed != expected or len(table) != len(expected):
            raise RuntimeError('replay physical egress policy table differs')
        effective = {}
        for target in self.targets:
            outward = self.route(target)
            returned = self.route(target, 'from', INNER, 'iif', state['tun'])
            original = state['physical_routes'][target]
            if (outward.get('gateway') != INNER or outward.get('dev') != state['tun']
                or returned.get('dev') != original.get('dev')
                or returned.get('gateway') != original.get('gateway')):
                raise RuntimeError('effective replay target route differs')
            effective[target] = {'outward': outward, 'physical_egress': returned}
        bypass = {address: self.route(address) for address in self.spec['management_destinations']}
        if any(self.route_fields(row) != self.route_fields(state['management_routes'][address])
               for address, row in bypass.items()):
            raise RuntimeError('management bypass route changed')
        return {'service': properties, 'effective_routes': effective,
                'management_routes': bypass, 'policy_table': table, 'policy_rules': rules}

    def namespace_setup(self):
        """Initialize only the namespace callback bound to this protected invocation."""
        self.load_state()
        if not self.owned_service(self.service_properties()):
            raise RuntimeError('namespace callback has no owned unit')
        if os.stat('/proc/self/ns/net').st_ino == os.stat('/proc/1/ns/net').st_ino:
            raise RuntimeError('refusing namespace setup in the guest main network namespace')
        addresses = self.read_json(['ip', '-j', '-4', 'address', 'show', 'dev', 'ingress'])
        if not any(item['local'] == INNER for link in addresses
                   for item in link.get('addr_info', [])):
            raise RuntimeError('namespace address differs from selected replay cohort')
        discovery = self._configure_router_discovery('ingress', INNER)
        self.command(['iptables', '-w', '-t', 'nat', '-A', 'PREROUTING', '-d', INNER,
                      '-j', 'DNAT', '--to-destination', OUTER])
        self.command(['iptables', '-w', '-t', 'nat', '-A', 'POSTROUTING',
                      '-o', 'ingress', '-j', 'MASQUERADE'])
        temporary = self.directory/'namespace-ready.tmp'
        descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT |
                             os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(descriptor, 'w') as stream:
                json.dump({'spec_sha256': self.digest, 'router_discovery': discovery}, stream)
            if temporary.stat().st_size > 65536:
                raise RuntimeError('namespace readiness exceeds its bound')
            if os.path.lexists(self.ready_path):
                raise RuntimeError('namespace readiness already exists')
            temporary.replace(self.ready_path)
        finally:
            temporary.unlink(missing_ok=True)
        while True:
            signal.pause()

    def start(self):
        """Start the selected guest workload and retain ownership through interruption."""
        if (os.path.lexists(self.state_path) or os.path.lexists(self.ready_path)
            or self.service_properties().get('LoadState') != 'not-found'):
            raise RuntimeError('replay already exists or needs owned cleanup')
        baseline = self.preflight()
        identity = self.check_build()
        if self.validation:
            self.capture_tool()
        user = pwd.getpwuid(int(os.environ['SUDO_UID']))
        if user.pw_uid == 0:
            raise RuntimeError('invoke replay through sudo from the admitted guest user')
        traces = [validate_trace(self.spec['traces'][name]['path'],
                                 self.spec['traces'][name]['sha256'])
                  for name in ('uplink', 'downlink')]
        state = {**self.initial_state(), **baseline, 'build_identity': identity, 'traces': traces}
        self.save_state(state)
        try:
            limits, logging = [], []
            if self.validation:
                self.queue_directory.mkdir(mode=0o700)
                os.chown(self.queue_directory, user.pw_uid, user.pw_gid)
                limits = ['--property=RuntimeMaxSec=120', '--property=LimitFSIZE=8388608']
                logging = ['--'+direction+'-log='+str(self.queue_directory/(direction+'.log'))
                           for direction in ('uplink', 'downlink')]
            self.command([
                'systemd-run', '--quiet', '--collect', '--unit='+self.unit,
                '--description='+self.description, '--uid='+user.pw_name, '--gid='+str(user.pw_gid),
                '--property=Type=exec', '--property=KillMode=mixed', '--property=TimeoutStopSec=10',
                *limits, '/usr/bin/env', 'SRC_TO_IGNORE='+OUTER, 'DEST_TO_IGNORE='+OUTER,
                str(BINARY), *logging, traces[0]['path'], traces[1]['path'],
                '--', 'sudo', '-n', '/usr/bin/python3',
                str(Path(__file__).resolve()), 'namespace', json.dumps(self.spec, sort_keys=True),
            ])
            state['service_started'] = True
            self.save_state(state)
            try:
                namespace_discovery = self.wait_ready()
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                try:
                    self.command([
                        'journalctl', '--boot', '--unit='+self.unit, '--lines=16',
                        '--output=json',
                        '--output-fields=MESSAGE,_SYSTEMD_UNIT,INVOCATION_ID,'
                        '_SYSTEMD_INVOCATION_ID', '--no-pager',
                    ], check=False)
                except BaseException:
                    pass  # Diagnostics cannot replace startup failure or prevent rollback.
                raise
            link = self.route(INNER)
            if link.get('prefsrc') != OUTER:
                raise RuntimeError('replay outer address differs from selected cohort')
            state['tun'] = link['dev']
            self.save_state(state)
            state['router_discovery'] = {
                'namespace': namespace_discovery,
                'outer': self._configure_router_discovery(state['tun'], OUTER)}
            self.save_state(state)
            self.apply_routing(self.routing_commands(state['tun']), state)
            observed = self.check(state)
            state['status'] = 'ready'
            self.save_state(state)
            return {**state, 'live': observed}
        except BaseException as error:
            try:
                self.stop()
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as cleanup:
                raise RuntimeError(
                    'replay startup failed: '+str(error)+'; cleanup: '+str(cleanup)) from error
            raise

    def capture_tool(self):
        """Check the existing native capture tool before validation replay can start."""
        _protected_file(TCPDUMP, modes=(0o755,))
        response = self.command([str(TCPDUMP), '--version'])
        version = response.stdout + response.stderr
        if 'tcpdump version ' not in version or 'libpcap version ' not in version:
            raise RuntimeError('native tcpdump/libpcap version is unavailable')
        return {'path': str(TCPDUMP), 'sha256': hashlib.sha256(TCPDUMP.read_bytes()).hexdigest(),
                'version': version}

    def physical_interface_identity(self):
        """Read the exact admitted Ethernet interface and its native unicast MAC."""
        rows = self.read_json(['ip', '-j', 'link', 'show', 'dev', self.interface])
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise RuntimeError('physical interface identity is unavailable')
        row, mac = rows[0], rows[0].get('address')
        if (row.get('ifname') != self.interface or row.get('link_type') != 'ether'
            or not isinstance(row.get('ifindex'), int) or isinstance(row['ifindex'], bool)
            or row['ifindex'] <= 0):
            raise RuntimeError('physical interface identity is unknown or non-Ethernet')
        if (not isinstance(mac, str)
            or re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', mac) is None
            or mac == '00:00:00:00:00:00' or int(mac[:2], 16) & 1):
            raise RuntimeError('physical interface identity is unknown or non-Ethernet')
        return {'ifname': self.interface, 'ifindex': row['ifindex'], 'mac': mac}

    def counter_snapshot(self):
        """Keep native whole-table counter text for exact owned-rule analysis by the caller."""
        started = time.time() * 1000
        value = self.command(['iptables-save', '-c', '-t', 'filter'])
        if value.stderr.strip() or len(value.stdout) > 1024 * 1024:
            raise RuntimeError('native firewall counter observation is ambiguous')
        return {'start_ms': started, 'end_ms': time.time() * 1000, 'raw': value.stdout}

    @staticmethod
    def _capture_limits():
        resource.setrlimit(resource.RLIMIT_FSIZE, (VALIDATION_CAP, VALIDATION_CAP))

    def observe(self):
        """Lease exactly two finite captures, acknowledging readiness only after attachment."""
        if not self.validation:
            raise ValueError('observation requires a finite validation invocation')
        state = self.load_state()
        self.check(state)
        tool = self.capture_tool()
        physical_identity = self.physical_interface_identity()
        self.capture_directory.mkdir(mode=0o700)
        children, streams, record, primary = [], [], None, None
        try:
            for name, interface in (('physical', self.interface), ('tun', state['tun'])):
                diagnostic = (self.capture_directory/(name+'.stderr')).open('xb')
                streams.append(diagnostic)
                # This stdlib-only guest helper is single-threaded; the child gets a fixed cap.
                # pylint: disable=subprocess-popen-preexec-fn
                child = subprocess.Popen(  # pylint: disable=consider-using-with
                    [str(TCPDUMP), '--immediate-mode', '-n', '-p', '-U', '-s', '65535',
                     '-Z', 'root', '-i', interface,
                     '-w', str(self.capture_directory/(name+'.pcap')),
                     'ip or ip6'],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=diagnostic,
                    preexec_fn=self._capture_limits,
                )
                children.append((name, interface, child))
            deadline = time.monotonic() + 8
            while True:
                attached = []
                for name, interface, child in children:
                    text = (self.capture_directory/(name+'.stderr')).read_bytes()
                    if child.poll() is not None or len(text) > 65536:
                        raise RuntimeError('owned capture exited before attachment: '+text.decode())
                    attached.append(('listening on '+interface+',').encode() in text)
                if all(attached):
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError('native captures did not attach')
                time.sleep(0.05)
            record = {'invocation_id': self.invocation_id, 'spec_sha256': self.digest,
                      'tool': tool, 'tun': state['tun'], 'before': self.counter_snapshot(),
                      'physical_interface': {'before': physical_identity},
                      'lease_seconds': 60, 'queue_framing': {
                          'tun_pi_bytes': 4,
                          'source_revision': self.spec['expected_build_recipe']['source_revision'],
                          'patch_sha256': self.spec['expected_build_recipe']['patch_sha256']}}
            print(json.dumps({'ready': True, **record}, sort_keys=True), flush=True)
            deadline = time.monotonic() + 60
            while True:
                if any(child.poll() is not None for _name, _interface, child in children):
                    raise RuntimeError('owned capture exited during validation')
                for directory in (self.queue_directory, self.capture_directory):
                    if any(path.stat().st_size >= VALIDATION_CAP for path in directory.iterdir()):
                        raise RuntimeError('validation log/capture byte cap reached')
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('validation observation lease expired')
                if select.select([sys.stdin], [], [], min(0.1, remaining))[0]:
                    if sys.stdin.readline() != 'stop\n':
                        raise RuntimeError('validation observation lease disconnected')
                    break
            record['after'] = self.counter_snapshot()
            record['physical_interface']['after'] = self.physical_interface_identity()
            if record['physical_interface']['after'] != physical_identity:
                raise RuntimeError('physical interface identity changed during capture')
        except BaseException as error:
            primary = error
        finally:
            errors = []
            for _name, _interface, child in children:
                try:
                    if child.poll() is None:
                        child.send_signal(signal.SIGINT)
                    try:
                        child.wait(timeout=3)
                    except subprocess.TimeoutExpired as error:
                        child.kill()
                        child.wait(timeout=2)
                        raise RuntimeError('capture required forced shutdown') from error
                    if child.returncode != 0:
                        raise RuntimeError('capture did not finalize successfully')
                except BaseException as error:
                    errors.append(error)
            for stream in streams:
                stream.close()
            if all(child.poll() is not None for _name, _interface, child in children):
                try:
                    descriptor = os.open(str(self.directory/'capture-closed'),
                                         os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                                         0o600)
                    with os.fdopen(descriptor, 'w') as receipt:
                        receipt.write(self.digest)
                except OSError as error:
                    errors.append(error)
            if primary is not None:
                if errors:
                    raise RuntimeError(str(primary)+'; capture cleanup: '
                                       +str(errors[0])) from primary
                raise primary
            if errors:
                raise RuntimeError('capture cleanup failed: '+str(errors[0]))
        for name, _interface, _child in children:
            text = (self.capture_directory/(name+'.stderr')).read_text()
            drops = re.findall(r'^([0-9]+) packets dropped by kernel$', text, re.MULTILINE)
            if drops != ['0']:
                raise RuntimeError('capture drop accounting absent or nonzero')
        path = self.directory/'observation.json'
        descriptor = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, 'w') as output:
            json.dump(record, output, sort_keys=True)
        return {'stopped': True, **record}

    @staticmethod
    def _validation_bytes(path, owner, diagnostic):
        info = path.lstat()
        size_limit = VALIDATION_CAP if diagnostic else VALIDATION_CAP - 1
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != owner or not 0 < info.st_size <= size_limit):
            raise RuntimeError('validation file is partial, unsafe or oversized')
        directory = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
            with os.fdopen(descriptor, 'rb') as stream:
                before = os.fstat(stream.fileno())
                if (before.st_uid != owner or not stat.S_ISREG(before.st_mode)
                    or before.st_nlink != 1 or before.st_size != info.st_size):
                    raise RuntimeError('validation input ownership changed')
                raw = stream.read(VALIDATION_CAP)
                after = os.fstat(stream.fileno())
                if (before.st_mtime_ns, before.st_ctime_ns, before.st_size) != (
                    after.st_mtime_ns, after.st_ctime_ns, after.st_size
                ):
                    raise RuntimeError('validation input changed during collection')
        finally:
            os.close(directory)
        if len(raw) != info.st_size or path.stat().st_size != info.st_size:
            raise RuntimeError('validation file changed after shutdown')
        return raw

    def _validation_stopped(self):
        """Require this exact protected finite shutdown receipt, with a bounded read."""
        receipt = self.directory/'validation-stopped'
        info = _protected_file(receipt, owner=os.geteuid(), modes=(0o600,))
        with os.fdopen(os.open(str(receipt), os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
            raw = stream.read(65)
        if info.st_size != 64 or raw != self.digest.encode('ascii'):
            raise RuntimeError('validation shutdown receipt differs')

    def collect(self, diagnostic=False):
        """Return only finalized bounded validation bytes after verified replay shutdown."""
        if not self.validation or os.path.lexists(self.state_path):
            raise RuntimeError('validation collection requires completed owned shutdown')
        self._validation_stopped()
        capture_closed = False
        try:
            capture_receipt = self.directory/'capture-closed'
            _protected_file(capture_receipt, owner=os.geteuid(), modes=(0o600,))
            capture_closed = capture_receipt.read_text() == self.digest
        except (OSError, RuntimeError):
            if not diagnostic:
                raise
        if not capture_closed and not diagnostic:
            raise RuntimeError('validation capture shutdown is unverified')
        files, unavailable = {}, {}
        paths = [(direction+'.log', self.queue_directory/(direction+'.log'))
                 for direction in ('uplink', 'downlink')]
        paths += [(name+'.'+suffix, self.capture_directory/(name+'.'+suffix))
                  for name in ('physical', 'tun') for suffix in ('pcap', 'stderr')]
        paths += [('observation.json', self.directory/'observation.json')]
        total = 0
        for name, path in paths:
            owner = int(os.environ['SUDO_UID']) if name.endswith('.log') else os.geteuid()
            try:
                if path.parent == self.capture_directory and not capture_closed:
                    raise RuntimeError('owned capture writers are not verified closed')
                raw = self._validation_bytes(path, owner, diagnostic)
            except (OSError, RuntimeError) as error:
                if not diagnostic:
                    raise
                unavailable[name] = type(error).__name__+': '+str(error)
                continue
            if total + len(raw) > 32 * 1024 * 1024:
                if diagnostic:
                    unavailable[name] = 'validation evidence total cap'
                    continue
                raise RuntimeError('validation evidence total cap')
            total += len(raw)
            files[name] = {'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest(),
                           'gzip_base64': base64.b64encode(gzip.compress(raw)).decode('ascii')}
        return {'invocation_id': self.invocation_id, 'spec_sha256': self.digest, 'files': files,
                'diagnostic_only': diagnostic, 'unavailable': unavailable}

    def collect_diagnostic(self):
        """Preserve safe available failure bytes without claiming complete capture or proof."""
        return self.collect(diagnostic=True)

    def verify_absence(self, state):
        """Read back absence of admitted routing resources after their exact inverse operations."""
        addresses = self.read_json(['ip', '-j', '-4', 'address', 'show'])
        if any(item['local'] in (INNER, OUTER) for link in addresses
               for item in link.get('addr_info', [])):
            raise RuntimeError('replay namespace addresses remain after service shutdown')
        if 'tun' not in state and state['undo']:
            raise RuntimeError('routing cleanup has no trustworthy TUN binding')
        for table in ('filter', 'nat'):
            result = self.command(['iptables', '-w', '-t', table, '-S'], check=False)
            if result.returncode or result.stderr.strip():
                raise RuntimeError('replay firewall absence cannot be checked')
            for line in result.stdout.splitlines():
                tokens = shlex.split(line)
                if any(token == '--comment' and tokens[index+1:index+2] == [self.comment]
                       for index, token in enumerate(tokens)):
                    raise RuntimeError('owned replay firewall rule remains')
        rules = self.read_json(['ip', '-N', '-j', '-4', 'rule', 'show'])
        if any(str(row.get('priority')) == PRIORITY and str(row.get('table')) == TABLE
               for row in rules):
            raise RuntimeError('replay source policy rule remains')
        # Query all tables: some iproute2 versions fail when an empty table no longer exists.
        routes = self.read_json(['ip', '-N', '-j', '-4', 'route', 'show', 'table', 'all'])
        table = [row for row in routes if str(row.get('table')) == TABLE]
        if table:
            raise RuntimeError('replay egress policy routes remain')
        if any(row.get('gateway') == INNER and
               str(ipaddress.IPv4Network(row.get('dst', '0.0.0.0/0'), strict=False).network_address)
               in self.targets for row in routes):
            raise RuntimeError('replay target route remains')

    def stop(self):
        """Attempt both cleanups even with damaged state; never stop a foreign unit."""
        if (self.validation and not os.path.lexists(self.state_path)
            and not os.path.lexists(self.ready_path)
            and os.path.lexists(self.directory/'validation-stopped')):
            self._validation_stopped()
            properties = self.service_properties()
            if self.owned_service(properties) and (
                properties.get('ActiveState') not in ('inactive', 'failed')
                or properties.get('MainPID') != '0' or properties.get('ControlPID') != '0'
            ):
                raise RuntimeError('owned replay service/processes remain')
            self.verify_absence(self.initial_state())
            return {'status': 'stopped', 'invocation_id': self.invocation_id,
                    'spec_sha256': self.digest, 'routing_absence': 'verified'}
        errors, state = [], None
        try:
            state = self.load_state()
            if self.undo_routing(state):
                errors.append('owned replay routing inverses failed')
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            errors.append('routing state cleanup: '+str(error))
        try:
            before = self.service_properties()
            if self.owned_service(before):
                self.command(['systemctl', 'stop', self.unit])
                after = self.service_properties()
                if self.owned_service(after) and (
                    after.get('ActiveState') not in ('inactive', 'failed')
                    or after.get('MainPID') != '0' or after.get('ControlPID') != '0'
                ):
                    raise RuntimeError('owned replay service/processes remain')
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            errors.append('service cleanup: '+str(error))
        if state is not None:
            try:
                self.verify_absence(state)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                errors.append('routing absence: '+str(error))
        if errors:
            raise RuntimeError('; '.join(errors)+'; retained replay state for recovery')
        if self.validation:
            descriptor = os.open(str(self.directory/'validation-stopped'),
                                 os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, 'w') as receipt:
                receipt.write(self.digest)
        self.state_path.unlink()
        self.ready_path.unlink(missing_ok=True)
        return {'status': 'stopped', 'invocation_id': self.invocation_id,
                'spec_sha256': self.digest, 'routing_absence': 'verified'}


def main():
    """Run only in the admitted guest; namespace callbacks use the same bound specification."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('start', 'check', 'stop', 'namespace',
                                          'observe', 'collect', 'collect_diagnostic'))
    parser.add_argument('spec', help='provider-admitted JSON specification')
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('run through sudo on the admitted guest')
    context = Replay(_json(args.spec))
    _private_directory(RUNTIME_ROOT)
    _private_directory(context.directory)
    if args.action == 'namespace':
        context.namespace_setup()
        return
    lock_path = RUNTIME_ROOT/'lock'
    descriptor = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            result = getattr(context, args.action)()
        except BaseException as error:
            print(json.dumps({'status': 'failed', 'invocation_id': context.invocation_id,
                              'error': type(error).__name__+': '+str(error),
                              'observations': context.observations}, sort_keys=True))
            raise
        print(json.dumps({'status': 'ok', 'result': result,
                          'observations': context.observations}, sort_keys=True))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as failure:
        print('Replay failed: '+str(failure), file=sys.stderr)
        sys.exit(1)
