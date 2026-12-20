"""Read R12 Linux memory fields and project authenticated private producer operands."""

import re

from modules.benchmarks import analysis

_LIMIT = 32 * 1024**2
_COLUMNS = ('total', 'used', 'free', 'shared', 'buff/cache', 'available')


def linux_memory(observation):
    """Preserve native units and reject a different or ambiguous Linux field layout."""
    lines = observation['free_raw'].splitlines()
    memory, = (line.split()[1:] for line in lines if line.startswith('Mem:'))
    analysis.require(tuple(lines[0].split()) == _COLUMNS and len(memory) == len(_COLUMNS)
                     and all(value.isdecimal() for value in memory)
                     and int(memory[2]) == observation['free_memory_bytes'],
                     'R12 free field layout or byte count differs')
    values = dict(zip(_COLUMNS, map(int, memory)))
    meminfo = {}
    for key in ('MemTotal', 'MemFree', 'MemAvailable'):
        matches = re.findall(r'^'+key+r':[ \t]+([0-9]+) kB$', observation['meminfo_raw'], re.M)
        analysis.require(len(matches) == 1, 'R12 meminfo field missing or repeated')
        meminfo[key] = {'text': matches[0], 'unit': 'kB'}
    return {'free_bytes': {key: values[key] for key in ('total', 'used', 'free', 'available')},
            'meminfo_original': meminfo}


def _response(artifacts, command):
    """Only the manifest supplies stream identity, size and digest."""
    name = command['receipt']+'.stdout'
    pin = artifacts[name]
    analysis.require(pin['path'] == 'benchmark/'+name, 'R12 operand stream path differs')
    return {**{key: pin[key] for key in ('path', 'size', 'sha256')},
            **{key: command[key] for key in ('receipt', 'before_ns', 'after_ns')}}


def _metric(selected, pin, record):
    """Carry both decoder operands and all compatible storage ordinals."""
    compatible = selected['request_compatible_ordinals']
    analysis.require(selected['status'] == 'phase_enclosed' and selected['value_attributed'] is True
                     and compatible and set(compatible) <= set(selected['storage_ordinals']),
                     'R12 joint attempt has an unverified producer point')
    return {'native_response': pin, 'api_timestamp': record['timestamp'],
            'api_window': record['window'],
            'producer_latest_timestamp_ns': selected['latest_timestamp_ns'],
            'storage_ordinals': selected['storage_ordinals'],
            'request_compatible_ordinals': compatible,
            'decoder_input_ordinals': selected['source_ordinals'],
            'producer_bounds': selected['bounds']}


def _sample(common, artifacts, pods, observation, verified):
    """Separate whole-worker readings from workload container readings."""
    worker = common['worker']
    values = verified['values']
    analysis.require(verified['linux_enclosed'] is True and set(values) == {
        'node/'+worker, *('pod/'+name for name in pods)}, 'R12 joint memory scope differs')
    pins = {key: _response(artifacts, command)
            for key, command in observation['raw_commands'].items()}
    yield {**common, 'kind': 'linux-worker', 'node': worker, **linux_memory(observation),
           'free_response': pins['free'], 'meminfo_response': pins['meminfo']}
    node = observation['node_metrics']
    yield {**common, 'kind': 'kubernetes-worker', 'node': worker,
           **_metric(values['node/'+worker], pins['node'], node),
           'memory_quantity': node['usage']['memory']}
    for name, uid in sorted(pods.items()):
        selected = values['pod/'+name]
        pod = observation['pod_metrics'][name]
        container, = pod['containers']
        yield {**common, 'kind': 'kubernetes-pod-container', 'name': name, 'pod_uid': uid,
               'namespace': pod['metadata']['namespace'], 'container_name': container['name'],
               'native_container_id': selected['current_container']['container_id'],
               **_metric(selected, pins['pods'], pod),
               'memory_quantity': container['usage']['memory']}


def _joint(data, phase):
    """Use the exact producer subset, preserving repeated query observations."""
    observations = {row['attempt']: row for row in data['observations']}
    verified = {row['attempt']: row for row in phase['attempts']}
    joint = phase['joint_attempts']
    analysis.require(len(observations) == len(data['observations']) == len(phase['attempts'])
                     and observations.keys() == verified.keys()
                     and joint == sorted(set(joint)) and len(joint) >= 2
                     and set(joint) <= observations.keys(), 'R12 joint attempt identity differs')
    for attempt in joint:
        yield observations[attempt], verified[attempt]


def _rows(result, documents, phases, job_uid):
    """Build the entire table within a compact JSON budget or return no table."""
    analysis.require(result['acceptance']['passed'] is True,
                     'R12 memory operand export requires terminal acceptance')
    worker, = [row['runtime_node'] for row in result['placements'] if row['role'] == 'worker']
    settings = result['resolved_inputs']
    identity = {'run_id': result['run_id'], 'arm': settings['arm'], 'density': settings['pods'],
                'worker': worker, 'job_uid': job_uid}
    remaining = _LIMIT-2
    rows = []
    for name in ('baseline', 'loaded'):
        data = documents[name]
        capture = data['clock_capture']
        common = {**identity, 'phase': name,
                  'phase_owner_raw_ns': [capture['before_ns'], capture['after_ns']],
                  'owner_boot_id': data['capture_bounds']['owner_boot_id'],
                  'worker_boot_id': data['node']['boot_id'],
                  'worker_node_uid': data['node']['node_uid']}
        for observation, verified in _joint(data, phases[name]):
            attempt = {**common, 'attempt': observation['attempt']}
            for row in _sample(attempt, result['artifacts'], data['pod_uids'],
                               observation, verified):
                remaining -= len(analysis.encode(row))
                analysis.require(remaining >= 0, 'R12 memory operand output budget exceeded')
                rows.append(row)
    return rows
