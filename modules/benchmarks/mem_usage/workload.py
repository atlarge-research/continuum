"""Warm one worker before measuring the same cached image with a parallel sleep Job."""

from modules.benchmarks import kube_best_effort, kube_sleep
from modules.benchmarks.kube_sleep_cache import CachedRun, WARMUP_LIMIT
from modules.benchmarks.mem_usage.measurement import PODS


def request(run, *, warmup):
    """Use one invocation selector and distinct names and phase labels."""
    token = run.directory.name
    phase = 'warmup' if warmup else 'measured'
    labels = {'continuum.io/run': token, 'continuum.io/phase': phase}
    return kube_sleep.job('mem-'+phase+'-'+token, labels, (run.worker_name,), run.reference,
                          runtime=run.runtime, pods=1 if warmup else PODS,
                          seconds=kube_sleep.REDPLANET.cache_seconds if warmup else 6000,
                          deadline=WARMUP_LIMIT if warmup else 900)


class MemoryRun(CachedRun):
    """Use the same BestEffort settings during warmup and measurement."""

    def job(self, *, warmup):
        return request(self, warmup=warmup)

    def check_measured(self, _worker, record, sandbox, containers):
        """Require BestEffort settings and the long sleep throughout the memory window."""
        kube_best_effort.check_binding(record, sandbox, containers, self.config_digest,
                                       runtime=self.runtime, snapshotter=self.snapshotter)
        kube_sleep.check_sleep(record, '6000')
