"""Replay a moved worker memory result without guest access or local timing assumptions."""

from modules.benchmarks.kube_sleep_replay import StoredWorkerMixin
from modules.benchmarks.mem_usage import runtime, workload


class _StoredRun(StoredWorkerMixin, workload.MemoryRun):
    """Use the original worker probes and both membership brackets."""

    procedure = runtime.PROCEDURE
    measurement_role = 'memory.json'
    verified_status = 'worker_memory_verified'
    # Up to 4096 command pairs, 235 inputs and twelve procedure and root artifacts.
    max_artifacts = 8439


verified_inputs = _StoredRun.verified_inputs
replay = _StoredRun.replay
