"""Scheduler-managed Burstable sleep Jobs for the Kubernetes startup comparison."""

from modules.benchmarks import kube_kata_bindings, kube_sleep
from modules.benchmarks.analysis import integer, require


PODS = 100
WARMUP_SECONDS = 30
SLEEP_SECONDS = 180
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
                         deadline=150 if warmup else 900)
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
