"""Acquire the optional R04 producer receipt through the existing Kata transport."""

import time

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.empty_kata import timing_inputs, trace
from modules.benchmarks.wasm_memory import metrics_producer

ROLE = 'resource-metrics-producer.json'
KIND = 'R04MetricsProducerCaptureV1'
COMMAND_LIMIT = 9
# Leave half the portable 2048-command ledger for ordinary capture and cleanup.
ADMISSION_LIMIT = 1024
AUX_STREAM_LIMIT = 256 * 1024
PREFIX_STREAM_LIMIT = metrics_producer.PREFIX_LIMIT + 4097


class Capture:
    """Record two independent producer acquisitions and retain their native references."""

    def __init__(self, run, bind_image):
        self.run = run
        self.bind_image = bind_image
        self.attempts = {}
        self.snapshots = {}
        self.errors = []

    def _error(self, stage, error):
        self.errors.append({'stage': stage, 'type': type(error).__name__,
                            'detail': str(error)[:512]})

    def observe(self, stage):
        """Bind Node, Deployment, ReplicaSet, Pod, CRI, process and mounted file."""
        run = self.run
        attempts = self.attempts[stage] = []
        deadline = time.monotonic()+20

        def call(guest, argv, *, payload=None):
            remaining = deadline-time.monotonic()
            trace.require(remaining > 0 and len(attempts) < COMMAND_LIMIT,
                          'R04 producer snapshot command or time bound')
            serial = run.serial
            attempt = {'command': None, 'vm_id': guest.vm_id, 'argv': list(argv)}
            attempts.append(attempt)
            try:
                raw = run.command(guest, argv, payload=payload, timeout=min(7, remaining),
                                  stream_limit=PREFIX_STREAM_LIMIT if payload is not None
                                  else AUX_STREAM_LIMIT)
                attempt['command_succeeded'] = True
                return raw
            finally:
                attempt.setdefault('command_succeeded', False)
                attempt['streams'] = {}
                if run.serial == serial+1:
                    command = f'command-{run.serial:04d}'
                    attempt['command'] = command
                    attempt['streams'] = {
                        suffix: run.artifacts[f'{command}.{suffix}']
                        for suffix in ('stdin', 'stdout', 'stderr')
                        if f'{command}.{suffix}' in run.artifacts}

        try:
            trace.require(run.serial+COMMAND_LIMIT <= ADMISSION_LIMIT,
                          'R04 producer snapshot would consume reserved command budget')
            reference, option = self.bind_image()
            run.nodes(query=lambda *argv: run.kube(*argv, command=call))
            guest, identity = metrics_producer.inspect_producer(
                call, run.controller, run.worker, reference, option)
            snapshot = metrics_producer.read_mounted_prefix(
                call, guest, identity, run.node_identities[guest.vm_id])
            self.snapshots[stage] = snapshot, attempts[-1]['command']
        except Exception as error:
            self._error(stage, error)

    def finish(self):
        """Retain partial attempts and keep resource replay separate from acquisition."""
        captured = False
        if set(self.snapshots) == {'before', 'after'}:
            try:
                before, after = (self.snapshots[point][0] for point in ('before', 'after'))
                metrics_producer.verify_prefix_growth(before, after)
                trace.require(before.evidence['owner_boot_id'] == after.evidence['owner_boot_id']
                              and before.evidence['owner_raw_ns'][1]
                              <= after.evidence['owner_raw_ns'][0],
                              'R04 producer owner clock changed or regressed')
                captured = True
            except ValueError as error:
                self._error('reconcile', error)
        self.run.save(ROLE, canonical_json({
            'kind': KIND, 'capture_status': 'captured' if captured else 'held',
            'attempts': self.attempts, 'errors': self.errors,
            'snapshots': {key: {'producer': snap.identity, 'frame': snap.evidence,
                                'command': command}
                          for key, (snap, command) in self.snapshots.items()},
            'successor_source_observed': timing_inputs.successor_source(self.run.node_artifact),
            'resource_inputs': self.run.artifacts.get('resource-inputs.json'),
            'resource_clock': self.run.artifacts.get(timing_inputs.RESOURCE_CLOCK_ROLE),
            'http_attribution_qualified': False, 'scientific_qualified': False,
        }))
