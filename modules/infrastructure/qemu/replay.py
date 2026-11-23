"""Stage and hold shared guest replay within an admitted QEMU deployment."""

from contextlib import contextmanager
from dataclasses import asdict
import base64
import hashlib
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import shlex
import select
import subprocess
import stat
import time
from uuid import uuid4
import zlib

import yaml

from infrastructure import replay as guest_replay
from infrastructure import replay_evidence
from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from input.configuration.replay_inputs import BUILTIN_TRACE_PAIRS
from modules.infrastructure.qemu.directed_links import _command, _measure, _publish_report


def prepare_inputs(settings, repo_root):
    """Verify coordinator inputs before admission; keep installed preset paths distinct."""
    if settings.trace_pair is None:
        return None
    custom = settings.wireless_preset == 'custom_mahimahi'
    if (not settings.emulation or (not custom and
        BUILTIN_TRACE_PAIRS.get(settings.wireless_preset) != settings.trace_pair)):
        raise ValueError('replay requires an enabled admitted trace pair')
    traces = asdict(settings.trace_pair)
    if custom:
        for trace in traces.values():
            guest_replay.validate_trace(trace['path'], trace['sha256'])
    root = Path(repo_root)
    role = root/'roles/infrastructure/mahimahi'
    defaults = yaml.safe_load((role/'defaults/main.yml').read_bytes())
    helper = root/'infrastructure/replay.py'
    recipe_files = (role/'tasks/main.yml', role/'tasks/source.yml',
                    root/'playbooks/infrastructure/qemu_prepare_replay_source.yml')
    component_hashes = ''.join(hashlib.sha256(path.read_bytes()).hexdigest()
                               for path in recipe_files)
    recipe_sha256 = hashlib.sha256(component_hashes.encode()).hexdigest()
    return {
        'preset': settings.wireless_preset, 'custom': custom, 'traces': traces,
        'helper_path': str(helper),
        'helper_sha256': hashlib.sha256(helper.read_bytes()).hexdigest(),
        'build_recipe': {
            'source_revision': defaults['mahimahi_repo_version'],
            'patch_sha256': defaults['mahimahi_patch_sha256'],
            'role_sha256': recipe_sha256,
            'compiler_environment': defaults['mahimahi_compiler_environment'],
        },
    }


# The admitted normal-user SSH transport streams bytes, avoiding argv-size limits
# and another upload service. Root creates only this invocation's protected files.
_UPLOAD = '''
import hashlib,os,pathlib,re,stat,sys
def layout(path):
    if re.fullmatch(r'/run/continuum-replay/[0-9a-f]{32}/helper.py',str(path)):
        return [(path.parent.parent,0o700),(path.parent,0o700)],0o600
    if re.fullmatch(r'/home/mahimahi/continuum-[0-9a-f]{32}-(uplink|downlink)',str(path)):
        return [(path.parent,0o755)],0o644
    raise ValueError('foreign replay upload path')
def main():
    path=pathlib.Path(sys.argv[1]); digest=sys.argv[2]; raw=sys.stdin.buffer.read()
    if hashlib.sha256(raw).hexdigest()!=digest:
        raise RuntimeError('replay upload checksum differs')
    directories,mode=layout(path)
    for directory,permissions in directories:
        if permissions==0o700:
            directory.mkdir(mode=permissions,exist_ok=True)
        info=directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid!=0
            or stat.S_IMODE(info.st_mode)!=permissions):
            raise RuntimeError('unprotected replay staging directory')
    descriptor=os.open(str(path),os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,mode)
    with os.fdopen(descriptor,'wb') as output:
        os.fchmod(output.fileno(),mode)
        output.write(raw)
    print(digest)
if __name__=='__main__':
    main()
'''


def _upload(deployment, guest, destination, raw, digest, *, report):
    if deployment.guard_check is not None:
        deployment.guard_check()
    argv = ['/usr/bin/ssh', *scoped_ssh_options(deployment.known_hosts), '-T',
            '-i', str(deployment.ssh_key), '--', f'{guest_login_name(guest.name)}@{guest.ip}',
            shlex.join(['sudo', '-n', '/usr/bin/python3', '-I', '-c', _UPLOAD,
                        destination, digest])]
    record = {'vm_id': guest.vm_id, 'action': 'stage', 'path': destination,
              'sha256': digest, 'size': len(raw)}
    report['uploads'].append(record)
    try:
        result = subprocess.run(argv, input=raw, capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        record['failure'] = str(error)
        raise
    record.update(returncode=result.returncode, stdout=result.stdout.decode(errors='replace'),
                  stderr=result.stderr.decode(errors='replace'))
    if result.returncode or record['stdout'].strip() != digest:
        raise RuntimeError('replay staging failed: '+record['stderr'])


def _specifications(launch, deployment, command):
    prepared = launch.config['qemu_replay']
    resources = {guest.placement.resource.vm_id: guest.placement.resource
                 for guest in launch.guests}
    guests = {guest.vm_id: guest for guest in deployment.allocations}
    specifications = []
    for vm_id, resource in sorted(resources.items()):
        if resource.tier != 'endpoint':
            continue
        guest = guests[vm_id]
        targets = []
        interface = None
        for target_id, target in sorted(guests.items()):
            if resources[target_id].tier not in ('cloud', 'edge'):
                continue
            routes = json.loads(command(vm_id, ['ip', '-j', '-4', 'route', 'get', target.ip]))
            if (not isinstance(routes, list) or len(routes) != 1
                or routes[0].get('prefsrc') != guest.ip or 'multipath' in routes[0]):
                raise ValueError('replay requires one admitted original physical target route')
            route = routes[0]
            if interface is not None and interface != route.get('dev'):
                raise ValueError('replay targets require one physical interface')
            interface = route.get('dev')
            targets.append({'address': target.ip, 'gateway': route.get('gateway')})
        addresses = json.loads(command(vm_id, ['ip', '-j', '-4', 'address', 'show']))
        prefixes = [item['prefixlen'] for link in addresses if link['ifname'] == interface
                    for item in link.get('addr_info', []) if item['local'] == guest.ip]
        if len(prefixes) != 1:
            raise ValueError('replay requires the exact admitted guest address and prefix')
        management = command(vm_id, ['/usr/bin/python3', '-I', '-c',
                                    'import os; print(os.environ["SSH_CONNECTION"].split()[0])'])
        management = str(IPv4Address(management.strip()))
        identifier = uuid4()
        traces = prepared['traces']
        if prepared['custom']:
            traces = {name: {**value, 'path': '/home/mahimahi/continuum-'+identifier.hex+'-'+name}
                      for name, value in traces.items()}
        specification = {
            'invocation_id': str(identifier), 'address': guest.ip+'/'+str(prefixes[0]),
            'interface': interface, 'targets': targets, 'management_destinations': [management],
            'traces': traces, 'expected_build_recipe': prepared['build_recipe'],
        }
        guest_replay.Replay(specification)  # Pure validation before any guest mutation.
        specifications.append((vm_id, specification))
    return specifications


def _invoke(command, vm_id, action, specification):
    context = guest_replay.Replay(specification)
    path = '/run/continuum-replay/'+context.directory.name+'/helper.py'
    raw = command(vm_id, ['sudo', '-n', '/usr/bin/python3', '-I', path,
                          action, json.dumps(specification, sort_keys=True)], timeout=120)
    response = json.loads(raw)
    if (not isinstance(response, dict) or response.get('status') != 'ok'
        or not isinstance(response.get('result'), dict)):
        raise RuntimeError('replay helper did not acknowledge '+action)
    result = response['result']
    if action in ('start', 'stop', 'collect', 'collect_diagnostic') and (
        result.get('invocation_id') != context.invocation_id
        or result.get('spec_sha256') != context.digest
        or (action == 'stop' and result.get('status') != 'stopped')
    ):
        raise RuntimeError('replay helper acknowledgement differs from admitted invocation')
    return response


class _Observer:  # pylint: disable=too-few-public-methods
    """Hold one existing SSH transport open as the guest helper's finite observation lease."""

    def __init__(self, deployment, guest, specification, record):
        if deployment.guard_check is not None:
            deployment.guard_check()
        context = guest_replay.Replay(specification)
        self.record, self.context = record, context
        # Start before SSH/attachment so the caller's deadline precedes the guest's lease.
        self.deadline = time.monotonic() + 60
        argv = ['/usr/bin/ssh', *scoped_ssh_options(deployment.known_hosts), '-T', '-i',
                str(deployment.ssh_key), '--', f'{guest_login_name(guest.name)}@{guest.ip}',
                shlex.join(['sudo', '-n', '/usr/bin/python3', '-I',
                            str(context.directory/'helper.py'), 'observe',
                            json.dumps(specification, sort_keys=True)])]
        self.process = subprocess.Popen(  # pylint: disable=consider-using-with
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            header, deadline = bytearray(), time.monotonic() + 15
            while not header.endswith(b'\n'):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                    raise TimeoutError('replay capture attachment acknowledgement timed out')
                chunk = os.read(self.process.stdout.fileno(), 1)
                if not chunk or len(header) >= 1024 * 1024:
                    raise RuntimeError('replay observer failed before attachment acknowledgement')
                header.extend(chunk)
            ready = json.loads(header)
            if (ready.get('ready') is not True
                or ready.get('invocation_id') != context.invocation_id
                or ready.get('spec_sha256') != context.digest
                or ready.get('lease_seconds') != 60):
                raise RuntimeError('replay capture readiness differs from this invocation')
            record['observer_ready'] = ready
        except BaseException as error:
            try:
                self.close()
            except BaseException as cleanup:
                error.add_note('Replay observer startup cleanup: '+str(cleanup))
            raise

    def close(self):
        """Require exact capture cleanup before the caller stops or collects replay."""
        try:
            output, errors = self.process.communicate(b'stop\n', timeout=12)
            self.record['observer_stderr'] = errors.decode(errors='replace')
            if len(output) <= 2 * 1024 * 1024:
                self.record['observer_stdout'] = output.decode(errors='replace')
            if len(output) > 2 * 1024 * 1024 or self.process.returncode or errors:
                raise RuntimeError('replay capture cleanup was not acknowledged')
            response = json.loads(output)
            result = response.get('result', {})
            if (response.get('status') != 'ok' or result.get('stopped') is not True
                or result.get('spec_sha256') != self.context.digest):
                raise RuntimeError('replay capture cleanup belongs to another invocation')
            self.record['observer_final'] = response
            if time.monotonic() > self.deadline:
                raise TimeoutError('replay observation shared time budget exhausted')
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait(timeout=2)
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                stream.close()


_SNAPSHOT = '''
import json,os,pathlib,stat,subprocess,sys,time
start=time.time()*1000
r=subprocess.run(['iptables-save','-c','-t','filter'],capture_output=True,text=True,timeout=5)
if r.returncode or r.stderr or len(r.stdout)>1048576: raise RuntimeError('counter snapshot failed')
queues={}
for direction in ('uplink','downlink'):
 p=pathlib.Path(sys.argv[1])/(direction+'.log')
 fd=os.open(str(p),os.O_RDONLY|os.O_NOFOLLOW)
 with os.fdopen(fd,'rb') as stream:
  info=os.fstat(stream.fileno())
  if not stat.S_ISREG(info.st_mode) or info.st_uid!=int(os.environ['SUDO_UID']):
   raise RuntimeError('unsafe queue snapshot')
  raw=stream.read(8388608)
 if not raw.endswith(b'\\n') or len(raw)>=8388608: raise RuntimeError('queue log cap/partial record')
 rows=[line.split() for line in raw.decode('ascii').splitlines() if not line.startswith('#')]
 kinds=[row[1] for row in rows]
 if 'd' in kinds: raise RuntimeError('queue dropped a probe')
 queues[direction]={'arrivals':kinds.count('+'),'departures':kinds.count('-')}
print(json.dumps({'start_ms':start,'end_ms':time.time()*1000,'raw':r.stdout,'queues':queues}))
'''

_MANAGEMENT = '''
import base64,hashlib,json,os,time
start=time.time()*1000
payload=(b'continuum replay management bypass\\n'*32)[:512]
connection=os.environ['SSH_CONNECTION'].split()
print(json.dumps({'start_ms':start,'end_ms':time.time()*1000,
 'connection':[connection[0],int(connection[1]),connection[2],int(connection[3])],
 'bytes':len(payload),'sha256':hashlib.sha256(payload).hexdigest(),
 'payload_base64':base64.b64encode(payload).decode('ascii')}))
'''


def _remaining(deadline, limit):
    seconds = int(deadline - time.monotonic())
    if seconds < 1:
        raise TimeoutError('finite replay shared time budget exhausted')
    return min(limit, seconds)


def _snapshot(command, vm_id, context, *, deadline):
    return json.loads(command(vm_id, ['sudo', '-n', '/usr/bin/python3', '-I', '-c',
                                      _SNAPSHOT, str(context.queue_directory)],
                              timeout=_remaining(deadline, 5)))


def _settle(command, vm_id, context, tun, deadline):
    """Wait for ten continuous drained/stable seconds, never beyond the existing lease."""
    deadline = min(deadline, time.monotonic() + 30)
    previous, quiet_since = None, None
    while True:
        _remaining(deadline, 5)
        snapshot = _snapshot(command, vm_id, context, deadline=deadline)
        signature = (snapshot['queues'], replay_evidence.counters(
            snapshot['raw'], context.comment, context.targets, context.interface, tun))
        drained = all(row['arrivals'] == row['departures']
                      for row in snapshot['queues'].values())
        now = time.monotonic()
        if not drained or signature != previous:
            quiet_since = now if drained else None
        elif quiet_since is not None and now - quiet_since >= 10:
            return snapshot
        previous = signature
        time.sleep(min(1, _remaining(deadline, 1)))


def _collect_validation(command, vm_id, specification, destination, report, *, diagnostic=False):
    action = 'collect_diagnostic' if diagnostic else 'collect'
    response = _invoke(command, vm_id, action, specification)
    if report['commands']:
        report['commands'][-1]['stdout'] = ['finalized evidence collection: '+str(destination)]
    files = response['result'].get('files')
    unavailable = response['result'].get('unavailable', {})
    expected = {'uplink.log', 'downlink.log', 'physical.pcap', 'tun.pcap',
                'physical.stderr', 'tun.stderr', 'observation.json'}
    if not isinstance(files, dict) or not set(files) <= expected:
        raise ValueError('invalid finalized replay file set')
    if ((not diagnostic and set(files) != expected)
        or response['result'].get('diagnostic_only', False) is not diagnostic):
        raise ValueError('incomplete finalized replay evidence')
    if (not isinstance(unavailable, dict)
        or not all(isinstance(reason, str) for reason in unavailable.values())
        or (diagnostic and set(unavailable) != expected - set(files))):
        raise ValueError('invalid replay diagnostic availability record')
    destination.parent.mkdir(mode=0o700, exist_ok=True)
    info = destination.parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError('replay evidence parent must remain private and owned')
    destination.mkdir(mode=0o700, exist_ok=False)
    decoded, references = {}, {}
    for name, row in files.items():
        if not isinstance(row, dict) or set(row) != {'bytes', 'sha256', 'gzip_base64'}:
            raise ValueError('invalid replay evidence descriptor')
        compressed = base64.b64decode(row['gzip_base64'], validate=True)
        decoder = zlib.decompressobj(31)
        raw = decoder.decompress(compressed, replay_evidence.CAP + 1)
        limit = replay_evidence.CAP if diagnostic else replay_evidence.CAP - 1
        if (not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
            or not 0 < len(raw) == row['bytes'] <= limit
            or hashlib.sha256(raw).hexdigest() != row['sha256']):
            raise ValueError('partial, oversized or corrupt collected replay evidence')
        output = destination/name
        with output.open('xb') as stream:
            output.chmod(0o600)
            stream.write(raw)
        decoded[name] = raw
        references[name] = {'path': str(output), **row}
    embedded = sum(len(row['gzip_base64']) for entry in report.get('finite_validation', ())
                   for archive in (entry.get('raw_files', {}),
                                   entry.get('diagnostic_collection', {}).get('raw_files', {}))
                   for row in archive.values())
    if embedded + sum(len(row['gzip_base64']) for row in references.values()) > 8 * 1024 * 1024:
        raise ValueError('portable replay evidence encoded byte cap')
    # The private files and bounded embedded bodies preserve the same exact native bytes.
    if report['commands']:
        report['commands'][-1]['stdout'] = ['finalized evidence saved: '+str(destination)]
    return decoded, references, unavailable


def _probe_exchanges(command, vm_id, context, guests, *, deadline):
    exchanges = []
    for index, target in enumerate(context.targets):
        target_id, = (key for key, row in guests.items() if row.ip == target)
        for reverse in (False, True):
            source_id = target_id if reverse else vm_id
            destination = guests[vm_id].ip if reverse else target
            nonce = uuid4().hex
            size = 73 + 17 * (2 * index + int(reverse))
            command(source_id, ['ping', '-n', '-c', '1', '-W', '2', '-s', str(size),
                                '-p', nonce, destination], timeout=_remaining(deadline, 5))
            exchanges.append({'request': [target, guests[vm_id].ip] if reverse
                              else [guests[vm_id].ip, target], 'size': size, 'nonce': nonce})
    return exchanges


def _finite_validation(deployment, command, vm_id, specification, entry, *, report, path):
    context = guest_replay.Replay(specification)
    guests = {guest.vm_id: guest for guest in deployment.allocations}
    guest = guests[vm_id]
    if len(context.targets) > 8:
        raise ValueError('finite replay proof supports at most eight admitted targets')
    observer, failure = None, None
    try:
        observer = _Observer(deployment, guest, specification, entry)
        deadline = observer.deadline - 12  # Reserve the existing owned-child cleanup bound.
        start = _settle(command, vm_id, context, entry['observer_ready']['tun'], deadline)
        entry['proof_start'] = start
        exchanges = _probe_exchanges(command, vm_id, context, guests, deadline=deadline)
        previous = _snapshot(command, vm_id, context, deadline=deadline)
        _remaining(deadline, 1)
        time.sleep(1)
        before = _snapshot(command, vm_id, context, deadline=deadline)
        if (previous['queues'] != before['queues'] or any(row['arrivals'] != row['departures']
                                                       for row in before['queues'].values())):
            raise ValueError('replay queues are not quiet and drained before management proof')
        management = json.loads(command(vm_id, ['/usr/bin/python3', '-I', '-c', _MANAGEMENT],
                                        timeout=_remaining(deadline, 5)))
        payload = base64.b64decode(management['payload_base64'], validate=True)
        expected = (b'continuum replay management bypass\n' * 32)[:512]
        if (payload != expected or management['bytes'] != len(expected)
            or management['sha256'] != hashlib.sha256(expected).hexdigest()):
            raise ValueError('management SSH transfer bytes differ')
        after = _snapshot(command, vm_id, context, deadline=deadline)
        if before['queues'] != after['queues']:
            raise ValueError('management transfer changed replay queue arrivals/departures')
        entry.update(exchanges=exchanges, management=management,
                     guard_before=before, guard_after=after, proof_end=after)
    except BaseException as error:
        failure = error
        raise
    finally:
        if observer is not None:
            try:
                observer.close()
            except BaseException as error:
                if failure is not None:
                    failure.add_note('Replay capture cleanup: '+str(error))
                else:
                    raise
    entry['stop'] = _invoke(command, vm_id, 'stop', specification)
    entry['cleanup'] = 'verified'
    raw, references, _unavailable = _collect_validation(
        command, vm_id, specification, path.parent/'replay-evidence'/context.directory.name, report)
    entry['raw_files'] = references
    observation = json.loads(raw['observation.json'])
    observation.update(endpoint=guest.ip, management=specification['management_destinations'],
                       endpoint_network=str(context.address.network),
                       proof_start=start, proof_end=after)
    def parsed(snapshot):
        native = replay_evidence.counters(snapshot['raw'], context.comment, context.targets,
                                          context.interface, observation['tun'])
        return {**snapshot, 'counters': native}
    observation['before'], observation['after'] = (parsed(observation['before']),
                                                  parsed(observation['after']))
    observation['proof_start'], observation['proof_end'] = parsed(start), parsed(after)
    before, after = parsed(before), parsed(after)
    entry['proof'] = replay_evidence.prove(raw, observation, exchanges, management, before, after,
                                         targets=tuple(context.targets))


def _stage(deployment, guest, prepared, specification, report, *, helper):
    context = guest_replay.Replay(specification)
    _upload(deployment, guest, str(context.directory/'helper.py'), helper,
            prepared['helper_sha256'], report=report)
    if prepared['custom']:
        for direction, trace in prepared['traces'].items():
            guest_replay.validate_trace(trace['path'], trace['sha256'])
            _upload(deployment, guest, specification['traces'][direction]['path'],
                    Path(trace['path']).read_bytes(), trace['sha256'][7:], report=report)


@contextmanager
def session(launch, deployment):
    """Drain all potentially started endpoints before QEMU can tear down their guests."""
    prepared = launch.config.get('qemu_replay')
    if prepared is None:
        yield
        return
    path = Path(launch.config['infrastructure']['base_path'])/'.continuum/replay_validation.json'
    report = {'schema_version': 1, 'status': 'incomplete', 'cleanup': 'unverified',
              'inputs': prepared,
              'bindings': json.loads(json.dumps([asdict(row) for row in deployment.bindings],
                                                default=str)),
              'commands': [], 'uploads': [], 'endpoints': [], 'probes': [], 'measurements': [],
              'configured_rate_context': 'physical_core_ceiling'}
    command = _command(launch, deployment, report)
    attempted, failure = [], None
    try:
        specifications = _specifications(launch, deployment, command)
        guests = {guest.vm_id: guest for guest in deployment.allocations}
        helper = Path(prepared['helper_path']).read_bytes()
        if hashlib.sha256(helper).hexdigest() != prepared['helper_sha256']:
            raise ValueError('replay helper changed after planning')
        if launch.config['qemu_netperf']:
            report['finite_validation'] = []
            for vm_id, ordinary in specifications:
                identifier = uuid4()
                validation = {**ordinary, 'invocation_id': str(identifier), 'validation': True}
                if prepared['custom']:
                    validation['traces'] = {
                        direction: {**trace, 'path': '/home/mahimahi/continuum-'
                                    + identifier.hex+'-'+direction}
                        for direction, trace in ordinary['traces'].items()}
                entry = {'vm_id': vm_id, 'specification': validation, 'cleanup': 'unverified'}
                report['finite_validation'].append(entry)
                _stage(deployment, guests[vm_id], prepared, validation, report, helper=helper)
                attempted.append((vm_id, validation, entry))
                entry['start'] = _invoke(command, vm_id, 'start', validation)
                _finite_validation(deployment, command, vm_id, validation, entry,
                                   report=report, path=path)
        for vm_id, specification in specifications:
            entry = {'vm_id': vm_id, 'specification': specification, 'cleanup': 'unverified'}
            report['endpoints'].append(entry)
            _stage(deployment, guests[vm_id], prepared, specification, report, helper=helper)
            # A timeout/lost response can follow a successful start. Record ownership first.
            attempted.append((vm_id, specification, entry))
            entry['start'] = _invoke(command, vm_id, 'start', specification)
        if launch.config['qemu_netperf']:
            _measure(launch, deployment, report, command,
                     listener_addresses={vm_id: guest_replay.OUTER
                                         for vm_id, _specification in specifications})
        yield
        for vm_id, specification, entry in attempted:
            if not specification.get('validation', False):
                entry['final_check'] = _invoke(command, vm_id, 'check', specification)
        report['status'] = 'complete'
    except BaseException as error:
        failure = error
        report.update(status='failed', failure=type(error).__name__+': '+str(error))
        raise
    finally:
        errors = []
        for vm_id, specification, entry in reversed(attempted):
            if entry['cleanup'] == 'verified':
                continue
            try:
                entry['stop'] = _invoke(command, vm_id, 'stop', specification)
                entry['cleanup'] = 'verified'
            except BaseException as error:
                errors.append(error)
                entry.update(cleanup='failed', cleanup_failure=str(error))
        report['cleanup'] = 'failed' if errors else 'verified'
        if errors:
            report['status'] = 'failed'
            if failure is not None:
                for error in errors:
                    failure.add_note('Replay cleanup: '+str(error))
            else:
                failure = RuntimeError('replay cleanup failed: '+str(errors[0]))
        for vm_id, specification, entry in reversed(attempted):
            if not specification.get('validation', False) or 'raw_files' in entry:
                continue
            if entry['cleanup'] != 'verified':
                entry['diagnostic_collection'] = {
                    'status': 'unavailable', 'failure': 'owned replay shutdown is unverified'}
                continue
            try:
                context = guest_replay.Replay(specification)
                _raw, references, unavailable = _collect_validation(
                    command, vm_id, specification,
                    path.parent/'replay-evidence'/(context.directory.name+'-diagnostic'),
                    report,
                    diagnostic=True)
                entry['diagnostic_collection'] = {
                    'status': 'diagnostic_only', 'raw_files': references,
                    'unavailable': unavailable}
            except BaseException as error:
                entry['diagnostic_collection'] = {'status': 'unavailable', 'failure': str(error)}
                report.setdefault('secondary_failures', []).append(
                    'Replay diagnostic collection VM '+str(vm_id)+': '+str(error))
                if failure is not None:
                    failure.add_note('Replay diagnostic collection: '+str(error))
        _publish_report(path, report, failure)
        if errors and report.get('failure') is None:
            raise failure
