"""Check the pinned stress-ng workload independently of the Kubernetes exit status."""

import re

from modules.benchmarks import kube_best_effort
from modules.benchmarks.analysis import require
from modules.benchmarks.empty.trace import cri_messages
from modules.benchmarks.stress.descriptor import FILESYSTEMS


JOB_DEADLINE_SECONDS = 300
_COMMAND = ['sh', '-c', 'stress-ng --cpu 1 --timeout $TIMEOUT']


def _timeouts(environment):
    return [entry for entry in environment if entry.startswith('TIMEOUT=')]


def check_image(image):
    """Confirm the pinned image still supplies the shell command and default timeout."""
    config = image['info']['imageSpec']['config']
    require(config['Cmd'] == _COMMAND and not config.get('Entrypoint')
            and _timeouts(config['Env']) == ['TIMEOUT=30s'], 'stress image command differs')


def check_binding(record, sandbox, containers, timeout, config_digest, *, runtime='runc'):
    """Compare CRI to containerd and check the command and limits in the stored OCI spec."""
    require(isinstance(runtime, str) and runtime in FILESYSTEMS, 'stress runtime differs')
    kube_best_effort.check_binding(record, sandbox, containers, config_digest,
                                   runtime=runtime, snapshotter=FILESYSTEMS[runtime])
    config = record['info']['config']
    spec = record['info']['runtimeSpec']
    require([e['value'] for e in config['envs'] if e['key'] == 'TIMEOUT'] == [timeout]
            and spec['process']['args'] == _COMMAND
            and _timeouts(spec['process']['env']) == ['TIMEOUT=30s', 'TIMEOUT='+timeout],
            'stress command or timeout differs')


def check_log(body, timeout):
    """Require the complete initial stress-ng transcript, including a successful CPU run."""
    lines = cri_messages(body).decode().split('\n')[:-1]
    prefix = 'stress-ng: info:  [1] '
    seconds = timeout.removesuffix('s')
    require(len(lines) == 3 and all(line.split(b' ', 2)[1] == b'stderr'
                                    for line in body.splitlines())
            and lines[0] == prefix+f'setting to a {seconds} second run per stressor'
            and lines[1] == prefix+'dispatching hogs: 1 cpu', 'stress workload log differs')
    match = re.fullmatch(re.escape(prefix)+r'successful run completed in ([0-9]{1,3}\.[0-9]{2})s'
                         r'(?: \(([0-9]{1,2}) mins?, ([0-9]{1,2}\.[0-9]{2}) secs?\))?', lines[2])
    require(match, 'stress completion log differs')
    elapsed = int(match[1].replace('.', ''))  # hundredths of a second
    require(100*int(seconds) <= elapsed <= 100*JOB_DEADLINE_SECONDS, 'stress duration differs')
    if elapsed >= 6000 or match[2]:
        require(elapsed >= 6000 and match[2] and divmod(elapsed, 6000)
                == (int(match[2]), int(match[3].replace('.', ''))),
                'stress completion duration differs')
