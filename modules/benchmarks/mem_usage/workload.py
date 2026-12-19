"""Warm one worker before measuring the same cached image with a parallel sleep Job."""

from modules.benchmarks import kube_sleep
from modules.benchmarks.kube_sleep_cache import CachedRun, WARMUP_LIMIT, WARMUP_SECONDS
from modules.benchmarks.mem_usage.measurement import PODS


def request(run, *, warmup):
    """Use one invocation selector and distinct names and phase labels."""
    token = run.directory.name
    phase = 'warmup' if warmup else 'measured'
    labels = {'continuum.io/run': token, 'continuum.io/phase': phase}
    return kube_sleep.job('mem-'+phase+'-'+token, labels, run.worker_name, run.reference,
                          runtime=run.runtime, pods=1 if warmup else PODS,
                          seconds=WARMUP_SECONDS if warmup else 6000,
                          deadline=WARMUP_LIMIT if warmup else 900)


class MemoryRun(CachedRun):
    """Use the same BestEffort settings during warmup and measurement."""

    def job(self, *, warmup):
        return request(self, warmup=warmup)
