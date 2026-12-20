"""Scheduler-managed Burstable sleep Jobs for the Kubernetes startup comparison."""

import time

from modules.benchmarks import kube_kata_bindings, kube_sleep
from modules.benchmarks.analysis import integer, require
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.kube_sleep_cache import CachedRun, WARMUP_LIMIT
from modules.benchmarks.kube_startup import phase_capture, timing
from modules.benchmarks.kube_startup.descriptor import SLEEP_SECONDS
from modules.benchmarks.mem_usage import bindings as worker_bindings

REQUEST_BYTES = 500*1024**2
ANSK = kube_sleep.SleepImage(
    ('sh', '-c', "echo 'Start the application'; sleep ${SLEEP_TIME}; "
                 "echo 'End the application'; echo '(alpine:3.18.4)'"),
    10, b'Start the application\nEnd the application\n(alpine:3.18.4)\n')


def _image(runtime, snapshotter):
    """Select the archived application's cache policy independently of the worker reply."""
    if (runtime, snapshotter) == ('runc', 'overlayfs'):
        return kube_sleep.REDPLANET
    require((runtime, snapshotter) in (('kata-qemu', 'overlayfs'), ('kata-qemu', 'devmapper'),
                                       ('kata-fc', 'devmapper')),
            'Unsupported startup runtime or snapshotter')
    return ANSK


def request(run, *, warmup):
    """Request half the worker CPUs for the cache Pod and 50m per measured application."""
    image = _image(run.runtime, run.snapshotter)
    token = run.directory.name
    phase = 'warmup' if warmup else 'measured'
    labels = {'continuum.io/run': token, 'continuum.io/phase': phase}
    pods = len(run.workers)*(1 if warmup else run.size.pods)
    job = kube_sleep.job('startup-'+phase+'-'+token, labels, run.workers, run.reference,
                         runtime=run.runtime, pods=pods,
                         seconds=image.cache_seconds if warmup else SLEEP_SECONDS[run.size.pods],
                         deadline=WARMUP_LIMIT if warmup else 900)
    app, = job['spec']['template']['spec']['containers']
    cpu = str(run.size.cores//2) if warmup else '50m'
    app['resources'] = {'requests': {'cpu': cpu, 'memory': '500Mi'}}
    return job


def check_binding(record, sandbox, containers, config_digest, *, runtime, snapshotter, warmup,
                  size, memory_bytes):
    """Compare the live settings with the phase and the worker's reported memory capacity."""
    image = _image(runtime, snapshotter)
    kube_kata_bindings.check_specs(record, sandbox, containers, config_digest,
                                   runtime=runtime, snapshotter=snapshotter, qos='burstable')
    # Kubernetes 1.27 scales the OOM score to the requested fraction of Node memory.
    require(integer(memory_bytes) >= REQUEST_BYTES, 'Worker memory below startup request')
    oom = max(3, min(999, 1000-1000*REQUEST_BYTES//memory_bytes))
    shares = size.cores//2*1024 if warmup else 50*1024//1000
    kube_kata_bindings.check_resources(record, sandbox, shares=shares, oom=oom)
    require(sandbox['info']['runtimeSpec']['process']['oomScoreAdj'] == -998,
            'Startup pause OOM priority differs')
    seconds = image.cache_seconds if warmup else SLEEP_SECONDS[size.pods]
    kube_sleep.check_sleep(record, str(seconds), image=image)


class StartupRun(CachedRun):
    """Time the measured create separately from warmup and pre-submission checks."""

    observe_workers = staticmethod(kube_kata_bindings.observe_workers)
    observe_clocks = phase_capture.observe
    phase_data: dict | None

    @property
    def sleep_image(self):
        """Use the same image policy for admission, warmup and the measured Job."""
        return _image(self.runtime, self.snapshotter)

    def job(self, *, warmup):
        return request(self, warmup=warmup)

    def cache_pair(self, worker, cid):
        """Check both active snapshots, the live route and the effective cache requests."""
        digest, rows, pool = kata.live_bindings(
            self.command, worker.guest, [cid], worker.boot, self.reference,
            runtime=self.runtime, snapshotter=self.snapshotter, owner=self.software_owner)
        (record, sandbox, bindings), = rows
        self.sids.add(sandbox['status']['id'])
        worker_bindings.active_pair(record, sandbox, self.runtime, self.reference)
        if self.runtime != 'runc':
            kata.trace.cri_vmm_pid(record, sandbox)
        require(digest == worker.configuration, 'Startup cache configuration changed')
        if self.snapshotter == 'devmapper':
            require(pool is not None, 'Startup cache pool missing')
            kube_kata_bindings.record_devices(rows, set())
            worker.cache_pool = pool
        require(sandbox['info']['image'] == self.pause
                and sandbox['info']['runtimeSpec']['process']['args'] == ['/pause'],
                'Startup cache sandbox differs')
        options = ({'type_url': 'containerd.runc.v1.Options', 'value': 'SAE='}
                   if self.runtime == 'runc' else None)
        for key, row in bindings.items():
            require(row['snapshot']['Name'] == key and row['snapshot']['Kind'] == 'Active'
                    and row['container']['Runtime']['Options'] == options,
                    'Startup cache snapshot or options differ')
        check_binding(record, sandbox, {k: v['container'] for k, v in bindings.items()},
                      self.config_digest, runtime=self.runtime,
                      snapshotter=self.snapshotter, size=self.size, warmup=True,
                      memory_bytes=self.node_identities[worker.guest.vm_id]['memory_bytes'])
        return record, sandbox

    def check_measured(self, worker, record, sandbox, containers):
        """Check measured shares and sleep against the original worker capacity."""
        check_binding(record, sandbox, containers, self.config_digest, runtime=self.runtime,
                      snapshotter=self.snapshotter, size=self.size, warmup=False,
                      memory_bytes=self.node_identities[worker.guest.vm_id]['memory_bytes'])

    def stamp(self):
        """Use only the owner's monotonic clock for cross-command intervals."""
        if self.phase_data is not None and 'origin' not in self.phase_data:
            before = phase_capture.raw_time()
            stamp = time.monotonic_ns()
            self.phase_data['origin'] = {'before_ns': before, 'monotonic_ns': stamp,
                                         'after_ns': phase_capture.raw_time()}
            return stamp
        return time.monotonic_ns()

    def _submit(self):
        if not self.cache:
            return super()._submit()
        self.phase_deadline = self._now()+timing.DEADLINE_SECONDS
        with timing.observe(self):
            return super()._submit()
