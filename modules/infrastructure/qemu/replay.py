"""Stage and hold shared guest replay within an admitted QEMU deployment."""

from contextlib import contextmanager
from dataclasses import asdict
import hashlib
from ipaddress import IPv4Address
import json
from pathlib import Path
import shlex
import subprocess
from uuid import uuid4

import yaml

from infrastructure import replay as guest_replay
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
    if action in ('start', 'stop') and (
        result.get('invocation_id') != context.invocation_id
        or result.get('spec_sha256') != context.digest
        or (action == 'stop' and result.get('status') != 'stopped')
    ):
        raise RuntimeError('replay helper acknowledgement differs from admitted invocation')
    return response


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
        for vm_id, specification in specifications:
            entry = {'vm_id': vm_id, 'specification': specification, 'cleanup': 'unverified'}
            report['endpoints'].append(entry)
            context = guest_replay.Replay(specification)
            _upload(deployment, guests[vm_id], str(context.directory/'helper.py'), helper,
                    prepared['helper_sha256'], report=report)
            if prepared['custom']:
                for direction, trace in prepared['traces'].items():
                    guest_replay.validate_trace(trace['path'], trace['sha256'])
                    _upload(deployment, guests[vm_id], specification['traces'][direction]['path'],
                            Path(trace['path']).read_bytes(), trace['sha256'][7:], report=report)
            # A timeout/lost response can follow a successful start. Record ownership first.
            attempted.append((vm_id, specification, entry))
            entry['start'] = _invoke(command, vm_id, 'start', specification)
        if launch.config['qemu_netperf']:
            _measure(launch, deployment, report, command,
                     listener_addresses={vm_id: guest_replay.OUTER
                                         for vm_id, _specification in specifications})
        yield
        for vm_id, specification, entry in attempted:
            entry['final_check'] = _invoke(command, vm_id, 'check', specification)
        report['status'] = 'complete'
    except BaseException as error:
        failure = error
        report.update(status='failed', failure=type(error).__name__+': '+str(error))
        raise
    finally:
        errors = []
        for vm_id, specification, entry in reversed(attempted):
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
        _publish_report(path, report, failure)
        if errors and report.get('failure') is None:
            raise failure
