"""Bounded raw R04 sources; neither fourteen-phase semantics nor clocks are qualified."""

# Reuse the concrete R03 source-custody implementation, never its workload or analyzer.
# pylint: disable=protected-access

import re
import time
from uuid import UUID

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.empty import runtime as r03, trace
from modules.software.kubecontrol.node_artifact import verify_node_artifact
from modules.software.kubecontrol.runtime import accept_kubectl_trace_stderr
from projects.columbo import analysis

COMPONENTS = ('apiserver', 'controller-manager', 'scheduler')
LEGACY_CODES = ('0400', '0401', '0200', '0028', '0277', '0202', '0124', '0204',
                '0500', '0504', '0505', '0514', '0517')
R04_PATCH_SHA256 = 'bc36a71cd539ce07e1e6622d1d4e78c1427940355c35d6c49c1ce591594b2bc1'
R04_SOURCE_COMMIT = '1b4ffff113e941f5197a7161b86e04f85ce40795'


def successor_source(artifact):
    """Recognize only the reviewed successor of the authenticated R03 node source."""
    return (artifact is not None and artifact.source.get('patch_sha256') == R04_PATCH_SHA256
            and artifact.source.get('commit') == R04_SOURCE_COMMIT)


def accept_create_stderr(stderr, stdout, request):
    """Accept the exact successor producer for one successful measured atomic Job create."""
    # Strict JSON numeric fields exclude booleans and floating timestamps/identities.
    # pylint: disable=unidiomatic-typecheck,too-many-locals
    if (not isinstance(stderr, bytes) or not stderr.endswith(b'\n') or b'\r' in stderr
            or len(stderr) > 3*analysis.LINE_CAP or len(stdout) > trace.RAW_CAP):
        return False
    lines = stderr.splitlines(keepends=True)
    if (len(lines) != 3 or any(len(line) > analysis.LINE_CAP for line in lines)
            or not accept_kubectl_trace_stderr(lines[0]+lines[2])):
        return False
    middle = re.fullmatch(
        rb'I(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01]) '
        rb'(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]\.[0-9]{6}'
        rb' +([1-9][0-9]*) continuum_r04\.go:46\] '
        rb'\[CONTINUUM-R04-CORRELATED-v1\] (\{[^\n]+\})\n', lines[1])
    if middle is None:
        return False
    try:
        record, response = analysis.decode(middle[2]), analysis.decode(stdout)
        if (type(record) is not dict or set(record) != {
                'schema_version', 'event', 'phase', 'wall_ns', 'component', 'pid',
                'local_event_id', 'namespace', 'job_name', 'job_uid', 'resource_version'}
                or type(response) is not dict or response.get('apiVersion') != 'batch/v1'
                or response.get('kind') != 'Job'):
            return False
        metadata = response['metadata']
        expected = request['metadata']
        first = re.search(rb' +([1-9][0-9]*) kubectl\.go:32\] %!s\(int64=([0-9]+)\)', lines[0])
        last = re.search(rb'int64=([0-9]+)', lines[2])
        return (type(metadata) is dict
                and all(type(record[key]) is int for key in (
                    'schema_version', 'pid', 'local_event_id', 'wall_ns'))
                and record['schema_version'] == record['local_event_id'] == 1
                and record['event'] == '0401' and record['phase'] == 'pre_create'
                and record['component'] == 'kubectl'
                and record['pid'] == int(middle[1]) == int(first[1])
                and int(first[2]) <= record['wall_ns'] <= int(last[1])
                and record['namespace'] == metadata['namespace'] == expected['namespace']
                == 'default'
                and record['job_name'] == metadata['name'] == expected['name']
                and metadata.get('labels') == expected['labels']
                and type(record['job_uid']) is str
                and record['job_uid'] == metadata['uid'] == str(UUID(metadata['uid']))
                and type(record['resource_version']) is str
                and re.fullmatch('[1-9][0-9]*', record['resource_version']) is not None
                and record['resource_version'] == metadata['resourceVersion'])
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        return False


class Capture(r03._Run):
    """Adapt existing current-source readers to the Kata driver's command and artifact custody."""

    # Existing source/image/transport operands are supplied by the benchmark driver.
    # pylint: disable-next=too-many-positional-arguments
    def __init__(self, driver, selection, phase, staged, forwards):
        super().__init__(driver.directory, driver.deployment, forwards, driver.controller,
                         driver.worker, {}, {}, None)
        self.driver = driver
        self.selection, self.phase, self.staged = selection, phase, staged
        self.errors = []
        self.validated = []
        self.started = False
        self.listing = None

    @property
    def root(self):
        return self.directory/'benchmark'/'timing-inputs'

    def save(self, name, raw):
        """Use the driver's exclusive artifact binding with distinct portable role names."""
        self.driver.save('timing-inputs/'+name, raw, artifact_role='timing.'+name)
        self.artifacts[name] = 'benchmark/timing-inputs/'+name
        return raw

    def command(self, guest, args, *, payload=None, timeout=30, receipt=None):
        """Delegate once; retain named aliases even when the driver's strict validation fails."""
        serial = self.driver.serial
        primary = None
        try:
            return self.driver.command(guest, args, payload=payload, timeout=timeout)
        except BaseException as error:
            primary = error
            raise
        finally:
            try:
                if receipt and self.driver.serial > serial:
                    prefix = f'command-{self.driver.serial:04d}'
                    for suffix, target in (('.stdin', receipt+'.stdin'),
                                           ('.stdout', receipt), ('.stderr', receipt+'.stderr')):
                        role = prefix+suffix
                        if role in self.driver.artifacts:
                            self.save(target,
                                      (self.directory/self.driver.artifacts[role]).read_bytes())
            except BaseException as error:
                if primary is None:
                    raise
                primary.add_note('Raw timing receipt alias: '+str(error))

    def kube(self, *args, payload=None, receipt=None):
        """Share one exact system-Pod listing across component checks at each boundary."""
        if args == ('get', 'pods', '--namespace=kube-system', '-o', 'json'):
            if self.listing is None:
                self.listing = super().kube(*args, payload=payload, receipt=receipt)
            elif receipt:
                self.save(receipt, self.listing)
            return self.listing
        return super().kube(*args, payload=payload, receipt=receipt)

    def attempt(self, label, action):
        """Retain partial collection holds without changing the independent functional verdict."""
        try:
            action()
            self.validated.append(label)
        except Exception as error:  # Every independent final source must still be attempted.
            self.errors.append({'stage': label, 'type': type(error).__name__,
                                'detail': str(error)[:512]})

    def component(self, role, suffix):
        """Extend the same static/mirror UID, CRI and process checks to the API server."""
        super().control_plane(suffix, role)
        if role == 'apiserver':
            before = self.components[role+'.'+str(self.controller.vm_id)]
            self.process(role, self.controller, before['identity'][2],
                         cid='containerd://'+before['identity'][1], suffix=suffix)
            if suffix == 'before':
                row, raw = self.read_log(role, self.controller, before['identity'][3], suffix)
                before.update(log=row, prefix=raw)

    def inputs(self):
        """Bind the actual instrumented node archive and four selected software images."""
        self.driver.node_artifact = None
        self.artifact = verify_node_artifact(self.selection.config['node_artifact'])
        trace.require(self.artifact.source['patch_sha256'] == trace.PATCH_SHA256
                      or successor_source(self.artifact),
                      'Unrecognized R04 instrumented source')
        self.software_images = r03.software_images(
            self.phase, self.selection, self.staged, self.forwards)
        self.driver.node_artifact = self.artifact

    def nodes_before(self):
        """Recheck the current guest bindings already owned by the functional driver."""
        self.ready_nodes('before')
        for vm_id, node in self.nodes.items():
            trace.require(self.driver.node_identities[vm_id] == {
                'node_uid': node['metadata']['uid'],
                'boot_id': node['status']['nodeInfo']['bootID']}, 'Current R04 Node changed')

    def kubelet_begin(self):
        """Bind the running node kubelet and retain one exact native journal cursor."""
        raw = self.command(self.worker, ('systemctl', 'show', 'kubelet', '--property=MainPID',
                                         '--value'), receipt='kubelet.pid')
        pid = int(raw)
        self.components['kubelet'] = {'pid': pid}
        self.process('kubelet', self.worker, pid, expected=self.artifact.member_hashes['kubelet'])
        raw = self.command(self.worker, ('sudo', '-n', 'journalctl', '-u', 'kubelet', '-n', '1',
                                         '--show-cursor', '--no-pager', '-o', 'json'),
                           receipt='kubelet.cursor')
        cursors = re.findall(rb'^-- cursor: (\S+)$', raw, re.MULTILINE)
        trace.require(len(cursors) == 1, 'Missing exact kubelet journal cursor')
        self.cursor = cursors[0].decode('ascii')

    def collect_kubelet(self, *, native_cap=32 * 1024 * 1024):
        """Allow hundred-Pod native metadata up to the existing transport ceiling."""
        super().collect_kubelet(native_cap=native_cap)

    def begin(self):
        """Start after warmup retirement; no new clock window or workload is launched."""
        self.root.mkdir(mode=0o700)
        self.started = True
        previous = self.driver.phase_deadline
        self.driver.phase_deadline = time.monotonic()+60
        try:
            self.attempt('inputs', self.inputs)
            self.attempt('nodes.before', self.nodes_before)
            for role in COMPONENTS:
                self.attempt(role+'.before', lambda role=role: self.component(role, 'before'))
            self.attempt('kubelet.before', self.kubelet_begin)
        finally:
            self.driver.phase_deadline = previous

    def finish(self):
        """Attempt every final source within one separate sixty-second collection budget."""
        previous = self.driver.phase_deadline
        self.driver.phase_deadline = time.monotonic()+60
        self.listing = None
        try:
            self.attempt('nodes.after', lambda: self.ready_nodes('after'))
            for role in COMPONENTS:
                self.attempt(role+'.raw', lambda role=role: self.collect_component_log(role))
                self.attempt(role+'.after', lambda role=role: self.component(role, 'after'))
            self.attempt('kubelet.raw', self.collect_kubelet)
        finally:
            self.driver.phase_deadline = previous
            applications = {name: path for name, path in self.driver.artifacts.items()
                            if name.startswith('measured-') and name.endswith('.application.cri')}
            complete = (not self.errors and len(applications) == 100
                        and set(self.streams) == {*COMPONENTS, 'kubelet'})
            self.driver.save('timing-inputs.json', canonical_json({
                'kind': 'KataR04RawTimingInputs', 'raw_complete': complete,
                'timing_qualified': False, 'errors': self.errors, 'validated': self.validated,
                'source': self.artifact.source if self.artifact else None,
                'streams_base': 'benchmark/timing-inputs', 'streams': self.streams,
                'processes': self.processes, 'raw_artifacts': self.artifacts,
                'applications': applications, 'legacy_codes': LEGACY_CODES,
                'measured_request': self.driver.artifacts.get('measured.request.json'),
                'measured_completion': self.driver.artifacts.get('measured.completed.json'),
                'command_receipts': self.driver.artifacts.get('commands.jsonl'),
                'holds': ['Raw operands only; fourteen-phase semantics and four CSVs held',
                          ('Successor atomic-create0401 is raw; timing joins remain held'
                           if successor_source(self.driver.node_artifact) else
                           'Atomic create has no apply-only0401; no substituted timestamp'),
                          'Anonymous/name-only markers have no inferred Pod/attempt binding',
                          'No causal clock window or calibrated timing qualification']}))
