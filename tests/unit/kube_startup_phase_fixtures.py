"""Synthetic worker-local native replies for two-worker startup breakdowns."""

from base64 import b64encode
from contextlib import contextmanager
from pathlib import Path
import shlex
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks import analysis
from modules.benchmarks.empty import clock, trace
from modules.benchmarks.empty_kata import trace as kata
from modules.benchmarks.kube_startup import phase_capture
from tests.unit.empty_clock_fixtures import observation


def observer(deployment, guest, uid, boot, token):
    """Match the two independent foreground observers to the assigned machines."""
    data = observation(f'node-{guest.vm_id}', uid, boot)
    data.update(run_id=token, argv=clock.observer_argv(deployment, guest, resource=True),
                observer_source_sha256=analysis.R04_RESOURCE_OBSERVER_SHA256,
                protocol=clock.R04_RESOURCE_PROTOCOL, stderr_encoding='base64')
    return data


@contextmanager
def clocks(wire):
    """Replace the live processes through publication only."""
    workspace = wire.locked.experiment.provider.config['base_path']
    ssh = Path(workspace)/'.continuum'/'ssh'
    wire.deployment.known_hosts = ssh/'known_hosts'
    wire.deployment.ssh_key = ssh/'id_rsa_continuum'
    with (patch.object(clock, 'Window') as make,
          patch.object(phase_capture, 'raw_time', side_effect=[500000000, 500000400, 8000000000])):
        def finish():
            deployment, guests, token, save = make.call_args.args
            for guest, node in guests:
                data = observer(deployment, guest, node['metadata']['uid'],
                                node['status']['nodeInfo']['bootID'], token)
                save('clock-'+data['clock_id']+'.json', canonical_json(data))

        make.return_value.finish.side_effect = finish
        yield


def trace_reply(host, path):
    """Return the matching Jaeger search result or the same trace by exact ID."""
    request = urlsplit(path)
    if request.query == 'raw=true':
        return host.traces[request.path.removeprefix('/api/traces/')]
    tags = decode_json(parse_qs(request.query)['tags'][0])
    cid = tags['container_id']
    assert (cid, tags['sandbox_id']) in host.native.pairs.values()
    key = analysis.sha(cid.encode())[:32]
    tags.update(source='runtime', package='katautils', subsystem='sandbox')
    span = {'traceID': key, 'spanID': 'a'*16, 'operationName': 'CreateContainer', 'processID': 'p',
            'tags': [{'key': k, 'type': 'string', 'value': v} for k, v in tags.items()]}
    row = {'traceID': key, 'spans': [span], 'processes': {'p': {'serviceName': 'kata'}}}
    host.traces[key] = canonical_json({'data': [row]})
    return host.traces[key]


def _journal(args, boot):
    cursor = 'boot='+boot
    entry = {'_BOOT_ID': boot, '_PID': '2099', 'MESSAGE': 'logged', '__CURSOR': cursor}
    start = canonical_json(entry)+b'\n'
    if '--show-cursor' in args:
        return start+b'-- cursor: '+cursor.encode()+b'\n'
    assert '--cursor='+cursor in args
    return start+canonical_json(dict(entry, __CURSOR=cursor+'-2'))+b'\n'


def reply(host, argv, payload):
    """Leave every ordinary admission, timing, binding and cleanup command to its real fixture."""
    args = tuple(shlex.split(argv[-1]))
    boot = host.run.boot
    if args == phase_capture.MAIN_PID:
        return b'2099\n'
    if (args == (*phase_capture.PYTHON, trace.NATIVE)
            and decode_json(payload).get('action') == 'process'):
        return canonical_json({'host_pid': 2099, 'namespace_pid': 2099, 'start_ticks': 89,
                               'executable_sha256': 'e'*64, 'cmdline_sha256': 'c'*64,
                               'boot_id': boot})
    if args[:5] == phase_capture.JOURNAL:
        return _journal(args, boot)
    if args == (*phase_capture.PYTHON, phase_capture.START_LOG_BATCH):
        line = b'1970-01-01T00:00:07.000000001Z stdout F Start the application\n'
        rows = [{'path': path, 'bytes': len(line), 'sha256': analysis.sha(line),
                 'data': b64encode(line).decode()} for path in decode_json(payload)['paths']]
        return canonical_json({'logs': rows, 'boot_id': boot})
    if args == (*phase_capture.PYTHON, kata.R04_RAW_TRACES):
        rows = [{'path': path, 'body': b64encode(trace_reply(host, path)).decode()}
                for path in decode_json(payload)['paths']]
        return canonical_json({'responses': rows})
    return None
