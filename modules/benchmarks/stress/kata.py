"""Identify the selected Kata runtime on each CPU worker."""

from dataclasses import dataclass, field

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.analysis import decode, require
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.empty_kata import trace
from modules.software.kube_kata.artifact import verify_archive


_CTR = ('sudo', '-n', 'ctr', '--address', kata.CONTAINERD, '-n', 'k8s.io')


@dataclass
class KataRuntime:
    """Hold verified software inputs and identities common to both Jobs."""
    hashes: dict
    owner: str
    reference: str
    runtime: str
    class_uid: str | None = None
    workers: dict = field(default_factory=dict)
    configurations: dict = field(default_factory=dict)
    pools: dict = field(default_factory=dict)
    devices: dict = field(default_factory=dict)

    @classmethod
    def from_software(cls, experiment, plan, staged, forwards):
        """Use the verified release archive and the software owner's staged collector."""
        software, = experiment.software
        phase, = (phase for phase in plan.phases if phase.phase == 'software')
        owner = 'software.module:'+software.id
        hashes = kata.archive_hashes(verify_archive(software.config['kata_artifact']))
        runtime = software.config['runtime']
        if runtime == 'kata-fc':
            hashes[kata.FC_EXECUTABLE] = kata.FIRECRACKER_SHA256
        reference = kata.jaeger_reference(phase.images, staged, forwards, owner)
        return cls(hashes, owner, reference, runtime)

    def observe(self, run, worker, route):
        """Check the selected handler, configuration and collector during and after each Job."""
        path = kata.FC_CONFIG if self.runtime == 'kata-fc' else kata.CONFIG
        raw = run.command(worker, ('sudo', '-n', 'cat', path))
        digest = kata.configuration_digest(raw, self.runtime)
        require(self.configurations[worker.vm_id] == digest, 'Kata config differs')
        docker = run.command(worker, ('sudo', '-n', 'docker', 'inspect',
                                      'continuum-kata-'+worker.uuid))
        previous = self.workers.get(worker.vm_id, {})
        collector = kata.collector_identity(docker, worker, self.owner, self.reference,
                                             previous.get('collector'))
        current = {'collector': collector, 'configuration_sha256': digest,
                   'route': route, 'runtime_class_uid': self.class_uid}
        if self.runtime == 'kata-fc':
            current['pool'] = self.pools[worker.vm_id]
        with run.lock:
            require(self.workers.setdefault(worker.vm_id, current) == current,
                    'Kata worker identity changed')
        return current

    def _storage(self, run, worker, rows, pool):
        """Keep the same pool across Jobs and reject aliases within a worker's current Job."""
        require(self.pools.setdefault(worker.vm_id, pool) == pool, 'Kata pool changed')
        known = self.devices.setdefault((worker.vm_id, run.warming), set())
        for _, _, containers in rows:
            for binding in containers.values():
                for key in ('device', 'device_number', 'thin_id'):
                    identity = (key, binding['devmapper'][key])
                    require(identity not in known, 'Kata snapshot device reused')
                    known.add(identity)

    def bind(self, run, worker, rows, digest, *, pool):
        """Match every live task to the VMM and parent shim on this specific worker."""
        uids = [sandbox['status']['metadata']['uid'] for _, sandbox, _ in rows]
        pids = [trace.cri_vmm_pid(record, sandbox) for record, sandbox, _ in rows]
        require(len(set(pids)) == len(rows), 'reused Kata VMM')
        tasks = run.command(worker, _CTR+('tasks', 'list'))
        for uid, pid in zip(uids, pids, strict=True):
            identity = run.cri[uid]
            require(trace.task_pid(tasks, identity['container_id'], identity['sandbox_id']) == pid,
                    'Kata CRI and ctr PID differ')

        native = decode(run.command(worker,
            ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', trace.NATIVE),
            payload=canonical_json({'pids': pids})))
        require(isinstance(native, list), 'Kata process batch differs')
        boot = run.nodes[worker.vm_id]['boot_id']
        with run.lock:
            # Even a partial reply can supply usable operands for the absence probe.
            run.processes.update(zip(uids, native, strict=False))
            require(len(native) == len(rows), 'Kata process batch differs')
            node = run.assigned[uids[0]]
            local = [row for uid, row in run.processes.items() if run.assigned[uid] == node]
            seen = {generation(row, boot, role)['pid']
                    for row in local for role in ('vmm', 'shim')}
            require(len(seen) == 2*len(local) and {row['vmm']['pid'] for row in native} == set(pids)
                    and all(row['vmm']['ppid'] == row['shim']['pid'] for row in native),
                    'Incomplete or reused Kata VMM or shim')
            # A complete set permits cleanup, even if the ordered binding fails below.
            del run.pending_cids[worker.vm_id]
            require(self.configurations.setdefault(worker.vm_id, digest) == digest,
                    'Kata config differs')
            if self.runtime == 'kata-fc':
                self._storage(run, worker, rows, pool)
        for pid, observed, (_, sandbox, bindings) in zip(pids, native, rows, strict=True):
            sid = sandbox['status']['id']
            kata.process_identity(observed, pid, sid, boot, self.hashes, runtime=self.runtime)
            require(all(row['snapshot'].get('Name') == key
                        and row['snapshot'].get('Kind') == 'Active'
                        for key, row in bindings.items()),
                    'Kata snapshot differs')


def generation(native, boot, role):
    """Check a VMM or shim independently so a bad sibling cannot hide a valid process."""
    record = native[role]
    pair = {'pid': record['pid'], 'start_ticks': record['start_ticks']}
    require(native['boot_id'] == boot
            and all(isinstance(n, int) and not isinstance(n, bool) and n > 0
                    for n in pair.values()) and pair['pid'] > 1, 'Kata generation differs')
    return pair
