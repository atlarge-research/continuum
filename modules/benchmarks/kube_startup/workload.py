"""Scheduler-managed Burstable sleep Jobs for the Kubernetes startup comparison."""

import time

from modules.benchmarks import kube_kata_bindings, kube_sleep
from modules.benchmarks.analysis import integer, require
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.kube_sleep_cache import CachedRun, WARMUP_LIMIT, WARMUP_SECONDS
from modules.benchmarks.kube_startup import timing
from modules.benchmarks.kube_startup.descriptor import PODS, SLEEP_SECONDS
from modules.benchmarks.mem_usage import bindings as worker_bindings

REQUEST_BYTES = 500*1024**2


def request(run, *, warmup):
    """Request half the worker CPUs for the cache Pod and 50m per measured application."""
    require(run.runtime == 'runc' and run.snapshotter == 'overlayfs',
            'Expected the default runc startup route')
    token = run.directory.name
    phase = 'warmup' if warmup else 'measured'
    labels = {'continuum.io/run': token, 'continuum.io/phase': phase}
    job = kube_sleep.job('startup-'+phase+'-'+token, labels, run.worker_name, run.reference,
                         runtime=run.runtime, pods=1 if warmup else PODS,
                         seconds=WARMUP_SECONDS if warmup else SLEEP_SECONDS,
                         deadline=WARMUP_LIMIT if warmup else 900)
    app, = job['spec']['template']['spec']['containers']
    app['resources'] = {'requests': {'cpu': '4' if warmup else '50m', 'memory': '500Mi'}}
    return job


def check_binding(record, sandbox, containers, config_digest, *, warmup, memory_bytes):
    """Compare the live settings with the phase and the worker's reported memory capacity."""
    kube_kata_bindings.check_specs(record, sandbox, containers, config_digest,
                                   runtime='runc', snapshotter='overlayfs', qos='burstable')
    # Kubernetes 1.27 scales the OOM score to the requested fraction of Node memory.
    require(integer(memory_bytes) >= REQUEST_BYTES, 'Worker memory below startup request')
    oom = max(3, min(999, 1000-1000*REQUEST_BYTES//memory_bytes))
    shares = (4000 if warmup else 50)*1024//1000
    kube_kata_bindings.check_resources(record, sandbox, shares=shares, oom=oom)
    require(sandbox['info']['runtimeSpec']['process']['oomScoreAdj'] == -998,
            'Startup pause OOM priority differs')
    kube_sleep.check_sleep(record, str(WARMUP_SECONDS if warmup else SLEEP_SECONDS))


class StartupRun(CachedRun):
    """Time the measured create separately from warmup and pre-submission checks."""

    def job(self, *, warmup):
        return request(self, warmup=warmup)

    def cache_pair(self, cid):
        """Bind both live runc snapshots and the effective requests of the cache Pod."""
        _, rows, _ = kata.live_bindings(self.command, self.worker, [cid], self.boot,
                                        self.reference, runtime=self.runtime)
        (record, sandbox, bindings), = rows
        self.sids.add(sandbox['status']['id'])
        worker_bindings.active_pair(record, sandbox, self.runtime, self.reference)
        require(sandbox['info']['image'] == self.pause
                and sandbox['info']['runtimeSpec']['process']['args'] == ['/pause'],
                'Startup cache sandbox differs')
        for key, row in bindings.items():
            require(row['snapshot']['Name'] == key and row['snapshot']['Kind'] == 'Active'
                    and row['container']['Runtime']['Options'] == {
                        'type_url': 'containerd.runc.v1.Options', 'value': 'SAE='},
                    'Startup cache snapshot or options differ')
        check_binding(record, sandbox, {k: v['container'] for k, v in bindings.items()},
                      self.config_digest, warmup=True,
                      memory_bytes=self.node_identities[self.worker.vm_id]['memory_bytes'])
        return record, sandbox

    def check_measured(self, record, sandbox, containers):
        """Check measured shares and sleep against the original worker capacity."""
        check_binding(record, sandbox, containers, self.config_digest, warmup=False,
                      memory_bytes=self.node_identities[self.worker.vm_id]['memory_bytes'])

    def stamp(self):
        """Use only the owner's monotonic clock for cross-command intervals."""
        return time.monotonic_ns()

    def _submit(self):
        if not self.cache:
            return super()._submit()
        self.phase_deadline = self._now()+timing.DEADLINE_SECONDS
        with timing.observe(self):
            return super()._submit()
