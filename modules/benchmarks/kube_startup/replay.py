"""Reconstruct the first complete Running observation from a moved startup result."""

from collections import deque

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
