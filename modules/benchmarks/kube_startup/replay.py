"""Reconstruct the first complete Running observation from a moved startup result."""

from collections import deque
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from modules.benchmarks.analysis import integer, require
from modules.benchmarks.kube_sleep_replay import StoredWorkerMixin
from modules.benchmarks.kube_startup import runtime, timing, workload


class _StoredRun(StoredWorkerMixin, workload.StartupRun):
    """Read only the recorded clock values. Derive command boundaries during replay."""

    procedure = runtime.PROCEDURE
    measurement_role = 'startup.json'
    verified_status = 'startup_observation_verified'
    # Up to 4096 command pairs, 236 inputs and thirteen procedure and root artifacts.
    max_artifacts = 8441

    def __init__(self, inputs):
        super().__init__(inputs)
        rows = inputs.document('owner-clock.json')['intervals']
        require(isinstance(rows, list) and 2 <= len(rows) <= timing.MAX_POLLS+1,
                'Invalid startup interval count')
        self.readings = deque(integer(row[key]) for row in rows
                              for key in ('before_ns', 'after_ns'))

    def observe_clocks(self):
        """Rebuild the expected observer arguments and use only recorded handshakes."""
        invocation = self.inputs.document('infrastructure.invocation')
        ssh = Path(invocation['workspace'])/'.continuum'/'ssh'
        self.deployment = SimpleNamespace(known_hosts=ssh/'known_hosts',
                                          ssh_key=ssh/'id_rsa_continuum')
        envelope = self.inputs.document('startup.json')['phase_clocks']
        workers = {key: self.inputs.document(f'clock-node-{state.guest.vm_id}.json')
                   for key, state in self.workers.items()}
        return nullcontext({**envelope, 'workers': workers})

    def observe_workers(self, pending, observe):
        """Keep all non-binding reads sequential, including the surrounding inventories."""
        if len(pending) == 1:
            observe(*next(iter(pending.items())))
            return
        guests = {name: worker.guest for name, worker in self.workers.items()}
        self.commands.observe_workers(pending, observe, guests, self.controller)

    def stamp(self):
        """Keep the original interval and spacing checks on the saved monotonic clock."""
        require(self.readings, 'Incomplete startup clock')
        return self.readings.popleft()


verified_inputs = _StoredRun.verified_inputs
replay = _StoredRun.replay
