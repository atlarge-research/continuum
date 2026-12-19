"""Reconstruct the declared stress inputs from a moved benchmark result."""

# Use the same guest hostname normalization as the live benchmark.
# pylint: disable=protected-access
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.analysis import decode, require
from modules.benchmarks.image_classification import runtime as shared
from modules.benchmarks.kube_kata_inputs import KubeKataInputs
from modules.benchmarks.stress import runtime
from modules.benchmarks.stress.cpu import completion_timing


def _measurements(inputs):
    """Match the saved owner readings and metric before replaying native acquisitions."""
    raw = inputs.read('cpu-samples.json')
    samples = decode(raw)['samples']
    require(isinstance(samples, list) and 3 <= len(samples) <= 1024
            and raw == canonical_json(runtime.cpu_series(samples)), 'stress sample series differs')
    roles = {role for role in inputs.result['artifacts'] if role.startswith('cpu-')}
    expected = {f'cpu-{i}.json' for i in range(1, len(samples)+1)}
    require(roles == expected | {'cpu-samples.json'}
            and all(inputs.read(f'cpu-{i}.json') == canonical_json(row)
                    for i, row in enumerate(samples, 1)), 'stress sample receipts differ')
    timing = inputs.document('completed.json')['timing']
    verified = completion_timing(samples, tuple(map(shared._hostname, inputs.workers)),
        submission_before_ns=timing['submission_before_ns'],
        last_incomplete_before_ns=timing['last_incomplete_before_ns'],
        terminal_before_ns=timing['terminal_before_ns'],
        terminal_after_ns=timing['terminal_after_ns'])
    elapsed = verified['observed_elapsed_ns']/1e9
    metric = {'stress.submission_to_observed_completion_seconds': elapsed}
    require(canonical_json(verified) == canonical_json(timing)
            and canonical_json(inputs.result['metrics']) == canonical_json(metric),
            'stress timing or reported metric differs')
    return samples, timing


class Inputs(KubeKataInputs):
    """Bind the plan and reported summary. Native Job and CPU checks are separate."""

    def __init__(self, directory):
        # The two Jobs share 32 MiB. Final cleanup gets another 16 MiB.
        super().__init__(directory, procedure='stress', roles=runtime.ROLES,
                         planned_scope=runtime.planned_scope, max_bytes=48*1024**2,
                         max_artifacts=6144)
        require(self.result['acceptance']['passed'] and
                self.result['outcome'] == {'status': 'succeeded', 'detail': None},
                'stress outcome differs')
        config = self.experiment.benchmark.config
        options = {k: config[k] for k in ('runtime', 'pods', 'stress_app_timeout')}
        count = options['pods']
        protocol = runtime.protocol(options, len(self.workers))
        require(self.read('protocol.json') == canonical_json(protocol)
                and canonical_json(self.result['resolved_inputs']) == canonical_json(options)
                and self.result['counts'] == {'applications.requested': count,
                                              'applications.completed': count},
                'stress procedure or counts differ')
        self.samples, self.timing = _measurements(self)

    def collector(self):
        """Derive Jaeger's immutable guest reference from the complete software cohort."""
        software, = self.experiment.software
        phase, = (p for p in self.plan.phases if p.phase == 'software')
        owner = 'software.module:'+software.id
        image, = (d for d in phase.images if d.owner == owner and d.role == 'jaeger')
        require(image.target_vm_ids == tuple(g.vm_id for g in self.workers)
                and image.expected_config_digest == runtime.kata.JAEGER_CONFIG
                and image.source_manifest_digest, 'stress collector declaration differs')
        authority, mapped = self.registry(image)
        repository = (mapped or image.local_name).partition(':')[0]
        return owner, f'{authority}/{repository}@{image.source_manifest_digest}'
