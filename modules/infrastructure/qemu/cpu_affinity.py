"""Check native workload-vCPU affinity and live bandwidth without changing policy."""

from decimal import Decimal
import json
import os
from pathlib import Path
import re
import stat
import time

from infrastructure.qemu import qemu


def masks(output):
    """Read C-locale virsh vcpuinfo, rejecting missing/duplicate or ambiguous masks."""
    observed, current = {}, None
    for line in output.splitlines():
        key, separator, value = line.strip().partition(':')
        if not separator:
            if line.strip():
                raise ValueError('Malformed native vCPU information')
            continue
        value = value.strip()
        if key == 'VCPU':
            if not re.fullmatch(r'0|[1-9][0-9]*', value):
                raise ValueError('Invalid native vCPU ID')
            current = int(value)
            if current in observed:
                raise ValueError('Duplicate native vCPU ID')
            observed[current] = None
        elif key == 'CPU Affinity':
            if (current is None or observed[current] is not None
                or not re.fullmatch(r'[y-]{1,65536}', value)):
                raise ValueError('Invalid or duplicate native vCPU affinity')
            observed[current] = tuple(index for index, flag in enumerate(value) if flag == 'y')
        elif key not in ('CPU', 'State', 'CPU time'):
            raise ValueError('Unknown native vCPU information field')
    if not observed or any(value is None or not value for value in observed.values()):
        raise ValueError('Missing native vCPU affinity')
    return observed


def bandwidth(output):
    """Read unique live scheduler fields, retaining extra native fields for inspection."""
    observed = {}
    for line in output.splitlines():
        if not line.strip():
            continue
        key, separator, value = line.strip().partition(':')
        key, value = key.strip(), value.strip()
        if not separator or not key or not value or key in observed:
            raise ValueError('Malformed or duplicate native scheduler field')
        observed[key] = value
    if observed.get('Scheduler') != 'posix':
        raise ValueError('Expected native POSIX scheduler information')
    for key in ('vcpu_period', 'vcpu_quota'):
        if not re.fullmatch(r'-?(?:0|[1-9][0-9]*)', observed.get(key, '')):
            raise ValueError('Missing or invalid native vCPU bandwidth')
        observed[key] = int(observed[key])
    return observed


def _observe_bandwidth(launch, owner, guest, domain, row, *, guard):
    """Compare explicit positive bandwidth with libvirt's live scheduler readback."""
    argv = ['env', 'LC_ALL=C', 'virsh', '--connect', 'qemu:///system',
            'schedinfo', '--live', domain.uuid]
    expected = {'vcpu_period': 100000,
                'vcpu_quota': int(Decimal(str(guest.placement.resource.spec.cpu_quota)) * 100000)}
    record = {'argv': argv, 'expected': expected, 'status': 'failed'}
    row['scheduler'] = record
    guard()
    [(output, errors)] = owner.process_on_owner(launch.config, argv, timeout_seconds=30)
    record.update(stdout='\n'.join(output), stderr='\n'.join(errors))
    if errors:
        raise RuntimeError(f'Native scheduler query failed for {domain.uuid}')
    actual = bandwidth(record['stdout'])
    record['observed'] = actual
    if expected['vcpu_quota'] == 0:
        record['status'] = 'unqualified-unlimited'
        return
    if any(actual[key] != value for key, value in expected.items()):
        raise RuntimeError(f'Effective vCPU bandwidth differs for {domain.uuid}')
    record['status'] = 'verified-positive-bandwidth'


def _append(launch, observation):
    """Keep raw successes and failures together beneath the held private runtime root."""
    parent = Path(launch.config['tmp_dir']).parent
    info = parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
        or info.st_mode & 0o022):
        raise RuntimeError('Untrusted QEMU CPU-affinity evidence directory')
    path = parent / 'cpu_affinity.jsonl'
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'ab') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
            raise RuntimeError('Untrusted QEMU CPU-affinity evidence file')
        stream.write(json.dumps(observation, sort_keys=True).encode() + b'\n')
        stream.flush()
        os.fsync(stream.fileno())


def observe(launch, domains):
    """Bracket exact native vCPU masks with domain checks under the existing guards.

    libvirt 8 qemuDomainGetVcpus uses virProcessGetAffinity on each vCPU PID:
    https://github.com/libvirt/libvirt/blob/v8.0.0/src/qemu/qemu_driver.c
    Scheduler parameters are a separate libvirt live readback. Neither observation
    proves continuous enforcement, host ancestor limits or exclusive CPU use.
    """
    if not launch.config['infrastructure']['cpu_pin']:
        return
    observation = {'schema_version': 1, 'started_ns': time.time_ns(), 'queries': [],
                   'status': 'failed', 'limits': 'Point vCPU affinity and live scheduler policy; '
                   'unlimited bandwidth remains unqualified; no host ancestor, continuous '
                   'enforcement or CPU exclusivity claim.'}
    try:
        guard = launch.config.get('_qemu_guard_check')
        if not callable(guard):
            raise RuntimeError('CPU-affinity verification requires held QEMU owner guards')
        guard()
        owners = {owner.name: owner for owner in launch.owners}
        bound = {(domain.owner_id, domain.name): domain for domain in domains}
        expected = {(guest.placement.owner_id, guest.name) for guest in launch.guests}
        if len(bound) != len(domains) or set(bound) != expected:
            raise RuntimeError('CPU-affinity domains differ from exact workload guests')

        def verify():
            guard()
            for owner in launch.owners:
                qemu.verify_bound_domains(launch.config, owner, tuple(
                    domain for domain in domains if domain.owner_id == owner.name))
            guard()

        verify()
        for guest in launch.guests:
            domain = bound[guest.placement.owner_id, guest.name]
            pins = guest.placement.cpu_pins
            argv = ['env', 'LC_ALL=C', 'virsh', '--connect', 'qemu:///system',
                    'vcpuinfo', domain.uuid]
            row = {'vm_id': guest.placement.resource.vm_id, 'owner_id': domain.owner_id,
                   'uuid': domain.uuid, 'name': domain.name, 'disks': domain.disks,
                   'planned_pins': pins, 'argv': argv}
            observation['queries'].append(row)
            guard()
            [(output, errors)] = owners[domain.owner_id].process_on_owner(
                launch.config, argv, timeout_seconds=30)
            row.update(stdout='\n'.join(output), stderr='\n'.join(errors))
            if errors:
                raise RuntimeError(f'Native vCPU affinity query failed for {domain.uuid}')
            actual = masks(row['stdout'])
            row['observed_masks'] = actual
            if actual != {index: (cpu,) for index, cpu in enumerate(pins)}:
                raise RuntimeError(f'Effective vCPU affinity differs for {domain.uuid}')
            _observe_bandwidth(launch, owners[domain.owner_id], guest, domain, row, guard=guard)
        verify()
        observation['status'] = 'verified'
    except BaseException as error:
        observation.update(error=str(error), completed_ns=time.time_ns())
        try:
            _append(launch, observation)
        except Exception as secondary:
            error.add_note(f'CPU-affinity evidence preservation failed: {secondary}')
        raise
    observation['completed_ns'] = time.time_ns()
    _append(launch, observation)
