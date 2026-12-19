"""Bounded evidence and clock validation for portable benchmark results."""

import calendar
from datetime import datetime
import hashlib
from ipaddress import IPv4Address, IPv4Network
import json
import os
import re
import stat

from input.configuration.runtime_receipt import decode_json as decode

TOTAL_CAP, LINE_CAP = 33554432, 65536
MAX_NS = 9223372036854775807
CAUSAL_OBSERVER_SHA256 = 'dd4cca2827617bfeae40a6c9a4d3bd5a328219cea9326113d0e9d4ec16006bc4'
R04_RESOURCE_OBSERVER_SHA256 = '28e6520180fc189c36f5dd292a2ddf7ce3907845bb7750519e7c47e9552cb965'


def require(condition, message):
    """Reject an input without repairing or inferring its contents."""
    if not condition:
        raise ValueError(message)


def sha(raw):
    """SHA-256 identity of observed bytes."""
    return hashlib.sha256(raw).hexdigest()


def encode(value):
    """Deterministic finite JSON representation."""
    return (json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")) + "\n").encode()


def integer(value, signed=False):
    """Reject booleans, floats, overflow and unsupported epochs."""
    require(type(value) is int and (-MAX_NS if signed else 0) <= value <= MAX_NS,
            "invalid integer nanoseconds")
    return value


def digest(value):
    """Require a complete explicit SHA-256, never an identity inferred from a name."""
    require(type(value) is str and re.fullmatch("[0-9a-f]{64}", value), "missing SHA-256 proof")
    return value


def read_input(root, row, remaining, cap=TOTAL_CAP):
    """Read only an explicit canonical regular file, once, with stable FD identity."""
    name = row["path"]
    require(type(name) is str and name and not name.startswith(("/", "\\"))
            and "\\" not in name and all(x not in ("", ".", "..") for x in name.split("/")),
            "unsafe input path")
    size = row["bytes"]
    require(type(size) is int and 0 <= size <= min(remaining, cap), "input byte cap")
    digest(row["sha256"])
    path = root / name
    for parent in path.parents:
        if parent == root:
            break
        require(stat.S_ISDIR(parent.lstat().st_mode) and not parent.is_symlink(), "input parent link")
    before = path.lstat()
    require(path.resolve(strict=True) == path and stat.S_ISREG(before.st_mode)
            and before.st_size == size, "input regular file/size differs")
    def identity(info):
        return tuple(getattr(info, x) for x in ("st_dev", "st_ino", "st_mode", "st_size",
                                               "st_mtime_ns", "st_ctime_ns"))
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    primary, raw = None, bytearray()
    try:
        require(identity(before) == identity(os.fstat(fd)), "input replaced at open")
        while True:
            part = os.read(fd, min(65536, size + 1 - len(raw)))
            if not part:
                break
            raw.extend(part)
            require(len(raw) <= size, "input grew during read")
        require(identity(before) == identity(os.fstat(fd)) == identity(path.lstat()), "input changed")
        require(len(raw) == size and sha(raw) == row["sha256"], "input SHA/size differs")
    except BaseException as error:
        primary = error
    try:
        os.close(fd)
    except BaseException as error:
        if primary is None:
            primary = error
        else:
            primary.__dict__.setdefault("__notes__", []).append("Input close: " + repr(error))
    if primary is not None:
        raise primary
    return bytes(raw)


def local_cloud_ips(provider, invocation, trust, guest_count):
    """Match a fresh local QEMU cloud and its one base to the recorded public guest pins."""
    addresses = provider['ip']
    prefix = f"{addresses['prefix']}.{addresses['middle']}"
    ips = tuple(str(IPv4Address(f'{prefix}.{host}')) for host in range(2, 2+guest_count))
    base = f"{addresses['prefix']}.{addresses['middle_base']}.2"
    reserved = sorted([*ips, base])
    gateway = provider.get('gateway', prefix+'.1')
    hosts = invocation['owners']
    require(isinstance(hosts, list) and len(hosts) == 1, 'local owner count differs')
    local = hosts[0]
    require(invocation['kind'] == 'ContinuumInvocation'
            and integer(invocation['schema_version']) == 1
            and invocation['workspace'] == provider['base_path']
            and local['owner_id'] == 'local' and local['real_root'] == invocation['workspace']
            and invocation['bridge'] == provider.get('bridge', 'virbr0')
            and invocation['gateway'] == gateway and gateway not in reserved
            and IPv4Address(gateway) in IPv4Network(f'{prefix}.0/16', strict=False)
            and integer(invocation['registry_port']) == provider.get('registry_port', 5000)
            and invocation.get('registry_namespace') == provider.get('registry_namespace')
            and base not in ips and invocation['reserved_ips'] == reserved,
            'local cloud invocation scope differs')
    pins = trust.decode('ascii').removesuffix('\n').split('\n')
    require(len(pins) == guest_count and all(re.fullmatch(
        r'\S+ ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-P][A-Za-z0-9+/]{42}', row) for row in pins)
        and {row.split()[0] for row in pins} == set(ips)
        and len({row.split()[2] for row in pins}) == guest_count, 'guest host keys differ')
    return ips


def timestamp(text):
    """Parse explicit timezone-aware CRI wall time without floating-point rounding."""
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)", text)
    require(match is not None, "unsupported CRI timestamp")
    parsed = datetime.strptime(match[1], "%Y-%m-%dT%H:%M:%S")
    offset = 0
    if match[3] != "Z":
        hours, minutes = map(int, match[3][1:].split(":"))
        require(hours <= 23 and minutes <= 59, "invalid timezone offset")
        offset = (hours * 60 + minutes) * 60 * (1 if match[3][0] == "+" else -1)
    return integer((calendar.timegm(parsed.timetuple()) - offset) * 1000000000
                   + int((match[2] or "").ljust(9, "0")))


def metrics_duration_ns(window):
    """Decode a positive, single-unit Metrics API duration exactly in nanoseconds."""
    require(isinstance(window, str), 'Metrics window must be a string')
    match = re.fullmatch(r'([0-9]+(?:\.[0-9]+)?)(ns|us|ms|s|m|h)', window)
    require(match is not None, 'Metrics window unit differs')
    value, unit = match.groups()
    units = {'ns': 1, 'us': 1000, 'ms': 10**6, 's': 10**9,
             'm': 60*10**9, 'h': 3600*10**9}
    whole, _, fraction = value.partition('.')
    duration, remainder = divmod(int(whole+fraction)*units[unit], 10**len(fraction))
    require(duration > 0 and remainder == 0, 'Metrics window precision differs')
    return duration


def metrics_interval(observation):
    """Return all possible endpoints of an encoded Kubernetes Metrics window."""
    duration = metrics_duration_ns(observation['window'])
    text = observation['timestamp']
    stamp = timestamp(text)
    decimals = re.search(r'\.(\d{1,9})', text)
    precision = 10**(9-len(decimals[1])) if decimals else 10**9
    return stamp-duration, stamp+precision-1


def _clock_frame(text, limit, expected=None):
    """Check one wire line and compare JSON types independently of whitespace."""
    require(isinstance(text, str) and len(text) <= limit and text.endswith('\n')
            and text.count('\n') == 1, 'causal clock line framing differs')
    require(len(text.encode()) <= limit, 'causal clock line byte cap')
    value = decode(text)
    if expected is not None:
        require(encode(value) == encode(expected), 'causal clock frame differs')
    return value


def validate_causal_clock(record, run_id, clock_id, *, resource=False):
    """Replay explicit clock handshakes without interpolation or a guessed clock rate."""
    # JSON scalar types are exact so booleans cannot impersonate integer operands.
    # pylint: disable=unidiomatic-typecheck
    protocol = 'r04-resource-envelope-v1' if resource else 'r03-causal-envelope-v1'
    expected_sha = R04_RESOURCE_OBSERVER_SHA256 if resource else CAUSAL_OBSERVER_SHA256
    require(type(record) is dict and record['protocol'] == protocol
            and record['run_id'] == run_id and record['clock_id'] == clock_id,
            'causal clock protocol/run differs')
    for key in ('node_uid', 'boot_id'):
        require(type(record[key]) is str and record[key], 'causal clock identity missing')
    require(digest(record['observer_source_sha256']) == expected_sha,
            'causal observer source differs')
    reference = record['reference']
    require(type(reference) is dict and reference['clock'] == 'CLOCK_MONOTONIC_RAW'
            and type(reference['boot_id']) is str and reference['boot_id']
            and record['owner_boot_id_after'] == reference['boot_id'],
            'causal reference clock/boot differs')
    require(type(record['returncode']) is int and record['returncode'] == 0
            and record['stderr'] == '' and record['errors'] == []
            and record['partial_stdout_b64'] == ''
            and record['remote_exit'] == 'normal_foreground_stop',
            'causal observer did not complete cleanly')
    ready, final, rows = record['ready'], record['final'], record['samples']
    require(type(ready) is dict and set(ready) == {'type', 'boot_id', 'armed', 'wall_ns'}
            and type(final) is dict and set(final) == {
                'type', 'id', 'boot_id', 'step_free', 'samples', 'wall_ns'},
            'causal terminal framing differs')
    _clock_frame(record['ready_raw'], 1024, ready)
    _clock_frame(record['final_raw'], 1024, final)
    require(ready['type'] == 'ready' and ready['armed'] is True
            and ready['boot_id'] == record['boot_id'], 'causal step watch was not armed')
    require(type(rows) is list and 2 <= len(rows) <= 20000,
            'causal sample count outside finite window')
    require(final['type'] == 'stopped' and final['step_free'] is True
            and final['boot_id'] == record['boot_id']
            and type(final['id']) is int and final['id'] == len(rows)
            and type(final['samples']) is int and final['samples'] == len(rows),
            'causal terminal step/window proof missing')
    _clock_frame(record['stop_request'], 128, {'action': 'stop', 'id': len(rows)})
    previous_wall, previous_after, samples = -1, -1, []
    for index, row in enumerate(rows):
        require(type(row) is dict and set(row) == {'request', 'before_ns', 'after_ns', 'response'},
                'causal sample framing differs')
        _clock_frame(row['request'], 128, {'action': 'sample', 'id': index})
        reply = _clock_frame(row['response'], 1024)
        require(type(reply) is dict and set(reply) == {'type', 'id', 'wall_ns', 'boot_id'}
                and reply['type'] == 'sample' and type(reply['id']) is int
                and reply['id'] == index and reply['boot_id'] == record['boot_id'],
                'causal sample response ID/boot differs')
        before, after, wall = (integer(row['before_ns']), integer(row['after_ns']),
                               integer(reply['wall_ns']))
        require(previous_after <= before <= after and wall > previous_wall,
                'causal clock or owner sample order differs')
        samples.append({'wall_ns': wall, 'before_ns': before, 'after_ns': after})
        previous_wall, previous_after = wall, after
    require(integer(ready['wall_ns']) <= samples[0]['wall_ns']
            and integer(final['wall_ns']) > samples[-1]['wall_ns'],
            'causal armed/terminal window differs')
    return {**record, 'samples': samples}


def causal_event(value, clock):
    """Enclose an event with outer request/response bounds of adjacent guest samples."""
    value = integer(value)
    for row in clock['samples']:
        if row['wall_ns'] == value:
            return {'raw_ns': value, 'lower_ns': row['before_ns'], 'upper_ns': row['after_ns']}
    for before, after in zip(clock['samples'], clock['samples'][1:]):
        if before['wall_ns'] <= value <= after['wall_ns']:
            return {'raw_ns': value, 'lower_ns': before['before_ns'],
                    'upper_ns': after['after_ns']}
    raise ValueError('event outside causal clock window')


def causal_order(before, after, *, same_clock):
    """Use correlated raw order in one watched domain and strict envelopes across domains."""
    return (before['raw_ns'] < after['raw_ns'] if same_clock
            else before['upper_ns'] < after['lower_ns'])
