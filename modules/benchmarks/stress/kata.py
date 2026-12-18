"""Identify the selected Kata-QEMU runtime on each CPU worker."""

from dataclasses import dataclass, field
import hashlib
import tomllib

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.analysis import decode, require
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.empty_kata import trace
from modules.software.kube_kata.artifact import verify_archive


RUNTIME = 'kata-qemu'
_CTR = ('sudo', '-n', 'ctr', '--address', kata.CONTAINERD, '-n', 'k8s.io')


@dataclass
class KataQemu:
    """Hold verified software inputs and identities common to both Jobs."""
    hashes: dict
    owner: str
    reference: str
    class_uid: str | None = None
    workers: dict = field(default_factory=dict)

    @classmethod
    def from_software(cls, experiment, plan, staged, forwards):
        """Use the verified release archive and the software owner's staged collector."""
        software, = experiment.software
        phase, = (phase for phase in plan.phases if phase.phase == 'software')
        owner = 'software.module:'+software.id
        hashes = kata.archive_hashes(verify_archive(software.config['kata_artifact']))
        return cls(hashes, owner, kata.jaeger_reference(phase.images, staged, forwards, owner))

    def observe(self, run, worker, route):
        """Check the selected handler, configuration and collector during and after each Job."""
        raw = run.command(worker, ('sudo', '-n', 'cat', kata.CONFIG))
        config = tomllib.loads(raw.decode())
        require(config['hypervisor']['qemu']['path'] == kata.QEMU
                and config['runtime']['enable_tracing'] is True, 'Kata config differs')
        docker = run.command(worker, ('sudo', '-n', 'docker', 'inspect',
                                      'continuum-kata-'+worker.uuid))
        previous = self.workers.get(worker.vm_id, {})
        collector = kata.collector_identity(docker, worker, self.owner, self.reference,
                                             previous.get('collector'))
        current = {'collector': collector, 'configuration_sha256': hashlib.sha256(raw).hexdigest(),
                   'route': route, 'runtime_class_uid': self.class_uid}
        with run.lock:
            require(self.workers.setdefault(worker.vm_id, current) == current,
                    'Kata worker identity changed')
        return current

    def bind(self, run, worker, record, sandbox):
        """Bind the sandbox and container to one live VMM, its parent shim and two snapshots."""
        uid = sandbox['status']['metadata']['uid']
        cid, sid = record['status']['id'], sandbox['status']['id']
        pid = trace.cri_vmm_pid(record, sandbox)
        tasks = run.command(worker, _CTR+('tasks', 'list'))
        require(trace.task_pid(tasks, cid, sid) == pid, 'Kata CRI and ctr PID differ')
        native = decode(run.command(worker,
            ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', trace.NATIVE),
            payload=canonical_json({'pid': pid})))
        # Retain the observed generations for cleanup even when later checks fail.
        with run.lock:
            run.processes[uid] = native
        boot = run.nodes[worker.vm_id]['boot_id']
        generations(native, boot)
        kata.process_identity(native, pid, sid, boot, self.hashes)
        for identifier in (sid, cid):
            snapshot = decode(run.command(worker,
                _CTR+('snapshots', '--snapshotter', 'overlayfs', 'info', identifier)))
            require(snapshot['Name'] == identifier, 'Kata snapshot differs')
        return native


def generations(native, boot):
    """Only address real observed VMM and shim generations on the original boot."""
    pair = [{'pid': native[key]['pid'], 'start_ticks': native[key]['start_ticks']}
            for key in ('vmm', 'shim')]
    require(native['boot_id'] == boot
            and all(isinstance(n, int) and not isinstance(n, bool) and n > 0
                    for row in pair for n in row.values())
            and all(row['pid'] > 1 for row in pair), 'Kata generation differs')
    return pair
