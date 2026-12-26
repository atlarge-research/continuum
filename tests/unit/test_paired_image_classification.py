"""Offline admission and native lifecycle evidence for one direct endpoint pair."""

from dataclasses import replace
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import _intent, prepare_lock
from modules.benchmarks.image_classification import runtime, resources
from modules.benchmarks.image_classification import paired_runtime as paired
from modules.benchmarks.execution import BenchmarkFailure
from modules.benchmarks.result_bundle import load_result_bundle
from modules.benchmarks.text_translation import descriptor as translation
from modules.runtime_dispatch import load_benchmark_runtime
from resource_manager.owned_plan import build_plan
from tests.unit.workload_fixtures import pilot_pin_fixture
from tests.unit.test_distributed_classification import prepared_case
from tests.unit.fast_fixtures import load_project
from tests.unit.test_scoped_image_classification import _worker_logs, _publisher_logs


def prepared_pair(*, local=False, pairs=1, config=None):
    """Resolve the public three-document shape without host-specific inputs."""
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        environment = {
            "schema_version": 1, "kind": "ContinuumEnvironment",
            "provider": {"name": "qemu", "config": {
                "base_path": "/tmp/continuum-paired-test", "cpu_pin": False,
                "delete_on_exit": True, "external_physical_machines": [], "netperf": True,
                "ip": {"prefix": "192.168", "middle": 190, "middle_base": 191},
            }},
        }
        software = {
            "schema_version": 1, "kind": "ContinuumSoftware",
            "software": {"modules": [{
                "id": "endpoints", "type": "endpoint_runtime",
                "assign_to": {"match": {"tier": "endpoint"}}, "config": {},
            }]},
        }
        experiment = {
            "schema_version": 1, "kind": "ContinuumExperiment",
            "use": {"environment": "environment.yaml", "software": "software.yaml"},
            "run": {"targets": ["infrastructure", "software", "benchmark"],
                    "registry_refresh": "missing"},
            "infrastructure": {
                "clusters": [
                    {"id": name, "tier": "endpoint", "resources": {"vms": {
                        "count": pairs, "spec": {"cores": cores, "memory_gb": memory,
                                             "cpu_quota": 1.0},
                    }}} for name, cores, memory in (("sender", 1, 1), ("worker", 2, 4))
                ],
                "network": {"emulation": True, "wireless_preset": "4g", "overrides": {},
                            "endpoint_pairs": [{
                                "first_vm_id": index, "second_vm_id": index + pairs,
                                "forward": {"delay_ms": 7.5, "jitter_ms": 0, "rate_mbps": 7.5},
                                "reverse": {"delay_ms": 12, "jitter_ms": 1, "rate_mbps": 5},
                            } for index in range(1, pairs + 1)]},
            },
            "benchmark": {
                "id": "classify", "type": "image_classification",
                "assign_to": {"match": {"cluster": "worker"}},
                "config": {"frequency": 5, "duration": 12, "applications_per_worker": 1,
                           "application_worker_cpu": 0.5, "application_worker_memory": 1.0,
                           "application_endpoint_cpu": 0.5, "application_endpoint_memory": 0.5,
                           "image_pins": pilot_pin_fixture()[1]},
            },
        }
        if local:
            experiment["infrastructure"]["clusters"] = [{
                "id": "local", "tier": "endpoint", "resources": {"vms": {
                    "count": 1, "spec": {"cores": 1, "memory_gb": 1, "cpu_quota": 0.5}}}}]
            experiment["infrastructure"]["network"]["endpoint_pairs"] = []
            experiment["benchmark"]["assign_to"] = {"match": {"tier": "endpoint"}}
            experiment["benchmark"]["config"]["image_pins"] = {
                "combined": pilot_pin_fixture()[1]["subscriber"]}
        experiment['benchmark']['config'].update(config or {})
        for name, value in (("environment", environment), ("software", software),
                            ("experiment", experiment)):
            (root / f"{name}.yaml").write_text(yaml.safe_dump(value), encoding="utf-8")
        return prepare_lock(resolve_experiment(root / "experiment.yaml"))


class PairedAdmissionTests(unittest.TestCase):
    """Exercise resolved intent and admission before any guest effects."""

    def test_multiple_explicit_pairs_are_admitted_without_effects(self):
        """Retain two, four and ten disjoint configured pairs."""
        for count in (2, 4, 10):
            with self.subTest(count=count):
                prepared = prepared_pair(pairs=count)
                self.assertIsNone(runtime.preflight(prepared))
                _, groups, _, _ = paired.planned_pairs(prepared.experiment, prepared.plan)
                self.assertEqual(groups, tuple((vm + count, vm)
                                               for vm in range(1, count + 1)))

    def test_explicit_processes_resolve_and_bind_each_worker_core_budget(self):
        """The explicit process count remains separate from its fractional CPU limit."""
        for count in (1, 2):
            prepared = prepared_pair(pairs=count, config={
                'application_worker_cpu': 1.5, 'application_worker_processes': 2})
            self.assertIsNone(runtime.preflight(prepared))
            _, _, _, options = paired.planned_pairs(prepared.experiment, prepared.plan)
            self.assertEqual(paired.worker_processes(options), 2)
        self.assertEqual(paired.worker_processes({'application_worker_cpu': 1.5}), 1)
        for invalid in (0, -1, True, 2.0, '2', None, 3):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                prepared = prepared_pair(config={'application_worker_processes': invalid})
                runtime.preflight(prepared)
        with self.assertRaises(ValueError):
            prepared_pair(local=True, config={'application_worker_processes': 1})

    def test_explicit_processes_reject_cloud_and_other_benchmark_stages(self):
        """Only the direct paired image procedure can consume this optional field."""
        prepared = prepared_case(2, 4)
        changed = replace(prepared.experiment, benchmark=replace(prepared.experiment.benchmark,
            config={**prepared.experiment.benchmark.config, 'application_worker_processes': 2}))
        with self.assertRaisesRegex(ValueError, 'direct paired'):
            prepare_lock(changed)
        with self.assertRaisesRegex(ValueError, 'unexpected key'):
            translation.DESCRIPTOR.resolve_options(dict(changed.benchmark.config),
                                                  Path('fixture'), 'benchmark.config')

    def test_figure4_mist_case_uses_actual_resolver_lock_and_dispatch(self):
        """Project only private profiles and pins into the tracked four-VM recipe."""
        root = Path(__file__).resolve().parents[2]
        original = prepared_pair(pairs=2)
        _, environment, software = _intent(json.loads(original.serialized)['payload']['settings'])
        environment.update(schema_version=1, kind='ContinuumEnvironment')
        software.update(schema_version=1, kind='ContinuumSoftware')
        document = yaml.safe_load((root/'projects/fastcontinuum-2023/r01-f04-qemu-mist.yaml')
                                  .read_bytes())
        document['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
        document['benchmark']['config']['image_pins'] = pilot_pin_fixture()[1]
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            for name, value in (('experiment', document), ('environment', environment),
                                ('software', software)):
                (path/(name+'.yaml')).write_text(yaml.safe_dump(value), encoding='utf-8')
            prepared = prepare_lock(resolve_experiment(path/'experiment.yaml'))
            selected = load_benchmark_runtime(prepared, repo_root=root)
        self.assertEqual(selected.procedure_id, 'image_classification')
        _, pairs, images, options = paired.planned_pairs(prepared.experiment, prepared.plan)
        self.assertEqual(pairs, ((1, 3), (2, 4)))
        self.assertEqual(images['subscriber'].target_vm_ids, (1, 2))
        self.assertEqual(images['publisher'].target_vm_ids, (3, 4))
        self.assertEqual(paired.worker_processes(options), 2)
        self.assertEqual([(pair.first_vm_id, pair.second_vm_id)
                          for pair in prepared.experiment.infrastructure.network.endpoint_pairs],
                         [(1, 3), (2, 4)])
        for pair in prepared.experiment.infrastructure.network.endpoint_pairs:
            for profile in (pair.forward, pair.reverse):
                self.assertEqual((profile.delay_ms, profile.jitter_ms, profile.rate_mbps),
                                 (7.5, 2.5, 7.21))
        self.assertEqual([(vm.spec.cores, vm.spec.memory_gb, vm.spec.cpu_quota)
                          for vm in prepared.experiment.infrastructure.resources],
                         [(2, 8, 1.0), (2, 8, 1.0), (2, 4, 0.5), (2, 4, 0.5)])

    def test_pair_assignment_preserves_cross_order_and_rejects_overlap(self):
        """Explicit network edges determine publishers; sorted zipping is unsafe."""
        self.assertEqual(paired.pair_assignments((3, 7), (1, 9), ((9, 3), (7, 1))),
                         ((3, 9), (7, 1)))
        for edges in (((1, 3),), ((1, 3), (1, 7)), ((1, 9), (3, 7))):
            with self.subTest(edges=edges), self.assertRaises(ValueError):
                paired.pair_assignments((3, 7), (1, 9), edges)

    def test_public_pair_plan_routes_exact_images_and_capability(self):
        """Target each OCI role to its explicitly assigned endpoint."""
        prepared = prepared_pair()
        phase = prepared.plan.phases[-1]
        self.assertEqual({image.role: image.target_vm_ids for image in phase.images},
                         {"publisher": (1,), "subscriber": (2,)})
        self.assertEqual(phase.actions[0].action.vm_ids, (1, 2))
        self.assertEqual(prepared.plan.phases[1].images, ())
        self.assertIsNone(runtime.preflight(prepared))

    def test_unsupported_shape_is_rejected_by_pure_runtime_preflight(self):
        """Missing pair, ambiguous worker and incomplete software are inadmissible."""
        prepared = prepared_pair()
        experiment = prepared.experiment
        variants = (
            replace(experiment, infrastructure=replace(
                experiment.infrastructure,
                network=replace(experiment.infrastructure.network, endpoint_pairs=()),
            )),
            replace(experiment, benchmark=replace(experiment.benchmark, assigned_vm_ids=(1, 2))),
            replace(experiment, software=(replace(experiment.software[0], assigned_vm_ids=(1,)),)),
        )
        for changed in variants:
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                runtime.preflight(replace(prepared, experiment=changed))

    def test_docker_subscriber_encoding_is_checked_before_effects(self):
        """A CRI-valid large CPU request cannot reach Docker deployment."""
        prepared = prepared_pair()
        options = dict(prepared.experiment.benchmark.config)
        # Valid for the existing CRI encoding, unsafe for Docker's NanoCpus arithmetic.
        options["application_worker_cpu"] = 100000
        resources.allocations(options)
        with self.assertRaisesRegex(ValueError, "Docker"):
            runtime.preflight(replace(prepared, experiment=replace(
                prepared.experiment,
                benchmark=replace(prepared.experiment.benchmark, config=options),
            )))

    def test_descriptor_plan_for_larger_endpoint_shape_is_rejected_before_deployment(self):
        """A valid image declaration plan does not silently authorize another worker."""
        prepared = prepared_pair()
        experiment = prepared.experiment
        extra = replace(experiment.infrastructure.resources[1], vm_id=3, index_in_cluster=1)
        changed = replace(
            experiment,
            infrastructure=replace(experiment.infrastructure,
                                   resources=(*experiment.infrastructure.resources, extra)),
            benchmark=replace(experiment.benchmark, assigned_vm_ids=(2, 3)),
            software=(replace(experiment.software[0], assigned_vm_ids=(1, 2, 3)),),
        )
        plan = build_plan(changed)
        self.assertEqual(plan.phases[-1].images[1].target_vm_ids, (2, 3))
        with self.assertRaisesRegex(ValueError, "disjoint endpoint pairs"):
            runtime.preflight(SimpleNamespace(experiment=changed, plan=plan))


def deployment_inputs(prepared):
    """Bind finite fake guests and staged images to the exact resolved declarations."""
    guests = tuple(SimpleNamespace(vm_id=vm.vm_id, name=f"endpoint{vm.vm_id}",
                                   ip=f"192.0.2.{vm.vm_id}", uuid=f"uuid-{vm.vm_id}")
                   for vm in prepared.experiment.infrastructure.resources)
    declaration = prepared.plan.phases[-1].images
    authority = "127.0.0.1:15300"
    staged = tuple(SimpleNamespace(
        local_name=image.local_name, bindings=((image.owner, image.role),),
        immutable_ref=(f"{authority}/{image.local_name.partition(':')[0]}"
                       f"@{image.source_digest}"),
        identity=SimpleNamespace(manifest_digest=image.source_digest,
                                 config_digest=image.expected_config_digest,
                                 platform="linux/amd64"),
    ) for image in declaration)
    forwards = SimpleNamespace(guests=guests, registry=SimpleNamespace(
        guest_authority=authority, destination=lambda image: image.local_name),
                               assert_live=mock.Mock())
    deployment = SimpleNamespace(bindings=guests, ssh_key=Path("/tmp/key"),
                                  known_hosts=Path("/tmp/pinned-hosts"))
    return deployment, staged, forwards


class DockerTranscript:
    """A native command transcript with real executor ownership/policy/collection checks."""
    # One dispatcher intentionally represents native operations rather than a framework.
    # pylint: disable=too-few-public-methods

    def __init__(self, staged, *, failure=None, count=2, roles=None):
        self.images = {image.bindings[0][1]: image for image in staged}
        self.records = {}
        self.started = set()
        self.commands = []
        self.failure = failure
        self.count = count
        self.roles = roles or {1: 'publisher', 2: 'subscriber'}

    def capture(self, argv, _payload, _timeout):
        """Respond with native Docker records while retaining exact operation ordering."""
        # pylint: disable=too-many-return-statements
        self_test = unittest.TestCase()
        self_test.assertIn("StrictHostKeyChecking=yes", argv)
        self_test.assertIn('UserKnownHostsFile="/tmp/pinned-hosts"', argv)
        args = shlex.split(argv[-1])
        vm = int(argv[-2].split("@")[1].rsplit(".", 1)[1])
        self.commands.append((vm, args))
        if args[0] == "python3":
            return 0, b"", b""
        operation = args[1:3]
        role = self.roles[vm]
        if self.failure == f"{role}.{' '.join(operation)}":
            return 1, b"", b"native failure\n"
        image = self.images[role]
        if args[1] == "version":
            return 0, b'{"Server":{"Version":"20.10.24"}}', b""
        if operation in (["image", "pull"], ["image", "inspect"], ["container", "create"]):
            self_test.assertEqual(args[-1], image.immutable_ref)
        if operation == ["image", "pull"]:
            return 0, b"pulled\n", b""
        if operation == ["image", "inspect"]:
            record = {"RepoDigests": [image.immutable_ref], "Os": "linux",
                      "Architecture": "amd64", "Id": image.identity.config_digest,
                      "Config": {}}
            return 0, json.dumps([record]).encode(), b""
        if operation == ["container", "ls"]:
            return 0, ((self.records[vm]["Id"] + "\n").encode() if vm in self.records else b""), b""
        if operation == ["container", "create"]:
            flags = dict(arg[2:].split("=", 1) for arg in args[3:] if arg.startswith("--")
                         and not arg.startswith(("--env=", "--label=")))
            record = {
                "Id": f'{vm:064x}', "Name": "/" + flags["name"],
                "Config": {"Image": image.immutable_ref, "Tty": False,
                           "Labels": dict(arg[8:].split("=", 1) for arg in args
                                          if arg.startswith("--label=")),
                           "Env": [arg[6:] for arg in args if arg.startswith("--env=")]},
                "Image": image.identity.config_digest, "RestartCount": 0, "Mounts": [],
                "HostConfig": {"Memory": int(flags["memory"]),
                               "NanoCpus": int(float(flags["cpus"]) * 10**9),
                               "CpuQuota": 0, "CpuPeriod": 0,
                               "NetworkMode": "host", "RestartPolicy": {"Name": "no"},
                               "Privileged": False, "Binds": None},
                "State": {"Status": "created", "ExitCode": 0, "OOMKilled": False,
                          "Error": "", "StartedAt": "0001-01-01T00:00:00Z",
                          "Running": False, "Pid": 0},
            }
            self.records[vm] = record
            return 0, (record["Id"] + "\n").encode(), b""
        if operation == ["container", "start"]:
            self.started.add(vm)
            self.records[vm]["State"].update(Status="running", StartedAt="2026-11-07T00:00:00Z",
                                               Running=True, Pid=123)
            return 0, b"started\n", b""
        if operation == ["container", "inspect"]:
            record = self.records[vm]
            if len(self.started) == len(self.roles) and not (self.failure == "running" and vm == 1):
                record["State"]["Status"] = "exited"
                record["State"].update(Running=False, Pid=0)
                if self.failure == "exit" and vm == 1:
                    record["State"]["ExitCode"] = 2
                if self.failure == "oom" and vm == 2:
                    record["State"]["OOMKilled"] = True
                if self.failure == "restart" and vm == 2:
                    record["RestartCount"] = 1
                if self.failure == "policy" and vm == 2:
                    record["HostConfig"]["Memory"] += 1
                if self.failure == "foreign" and vm == 2:
                    record["Config"]["Labels"]["continuum.io/run"] = "foreign"
            return 0, json.dumps([record]).encode(), b""
        if operation == ["container", "logs"]:
            logs = _worker_logs() if role == 'subscriber' else _publisher_logs()
            if self.count == 60:
                logs = []
                for index in range(60):
                    stamp = f"2026-11-07T00:00:00.{index:06d}Z"
                    if role == 'subscriber':
                        logs.extend((f"{stamp} [ForkPoolWorker-1] Read image and apply ML",
                                     f"{stamp} [ForkPoolWorker-1] Get item",
                                     f"{stamp} [ForkPoolWorker-1] Latency (ns): 1000",
                                     f"{stamp} [ForkPoolWorker-1] Processing (ns): 2000"))
                    else:
                        logs.extend((f"{stamp} Sending data (bytes): 100",
                                     f"{stamp} Preparation and preprocessing (ns): 1000",
                                     f"{stamp} Latency (ns): 1500"))
                if role == 'subscriber':
                    logs.append(f"{stamp} Finished, processed images: 60")
                else:
                    logs.extend((f"{stamp} Finished, sent 60 images",
                                 f"{stamp} All 60 images have been received back"))
            if role == 'subscriber' and self.failure != "readiness":
                environment = dict(item.split('=', 1) for item in self.records[vm]['Config']['Env'])
                processes = int(environment['CPU_THREADS'])
                if self.failure == 'processes':
                    processes = 1
                logs = ["2026-11-07T00:00:00Z Subscribed to topic",
                        *[f'2026-11-07T00:00:00Z [ForkPoolWorker-{index}] Preparations finished'
                          for index in range(1, processes+1)], *logs]
            if self.failure == "counts" and vm == 2:
                logs = [line for line in logs if "Processing (ns): 2000" not in line]
            return 0, ("\n".join(logs) + "\n").encode(), b""
        if operation == ["container", "rm"]:
            del self.records[vm]
            return 0, b"removed\n", b""
        raise AssertionError(args)


class PairedLifecycleTests(unittest.TestCase):
    """Exercise lifecycle and portable results against native command responses."""

    def run_case(self, failure=None, count=2, *, guest_release=None, config=None):
        """Run the actual executor with one admitted fake transport and private output."""
        prepared = prepared_pair(config=config)
        options = dict(prepared.experiment.benchmark.config)
        options.update(frequency=5 if count == 60 else 2, duration=12 if count == 60 else 1)
        experiment = replace(prepared.experiment,
                             benchmark=replace(prepared.experiment.benchmark, config=options))
        deployment, staged, forwards = deployment_inputs(prepared)
        if guest_release is not None:
            deployment.guest_release = guest_release
        # Keep evidence until unittest cleanup, including after assertions fail.
        temporary = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name) / ("a" * 32)
        directory.mkdir(mode=0o700)
        transcript = DockerTranscript(staged, failure=failure, count=count)
        clock = failure in ('readiness', 'processes', 'running')
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(paired, "capture",
                                                   side_effect=transcript.capture))
            stack.enter_context(mock.patch.object(paired.time, "sleep"))
            if clock:
                stack.enter_context(mock.patch.object(
                    paired.time, "monotonic", side_effect=iter(range(0, 10000, 100)),
                ))
            try:
                evidence = runtime.run_benchmark(experiment, prepared.plan, deployment, None,
                                                 staged, forwards, directory)
            except BenchmarkFailure as exc:
                evidence = exc.evidence
        return directory, evidence, transcript, prepared

    def test_explicit_processes_drive_single_pair_environment_and_readiness(self):
        """Two subscriber processes do not require changing the 1.5 CPU Docker limit."""
        options = {'application_worker_processes': 2, 'application_worker_cpu': 1.5,
                   'frequency': 2, 'duration': 1}
        _, evidence, transcript, _ = self.run_case(config=options)
        self.assertEqual(evidence.status, 'succeeded', evidence.detail)
        creates = [args for _vm, args in transcript.commands
                   if args[1:3] == ['container', 'create']]
        self.assertTrue(any('--env=CPU_THREADS=2' in args and '--cpus=1.500' in args
                            for args in creates))
        _, evidence, transcript, _ = self.run_case('processes', config=options)
        self.assertEqual(evidence.status, 'readiness_timeout', evidence.detail)
        self.assertEqual(evidence.cleanup, 'succeeded')
        self.assertEqual(transcript.records, {})

    def test_single_pair_explicit_process_total_is_bound_to_closed_lock(self):
        """The FAST reader checks explicit totals even without a grouped artifact."""
        # pylint: disable=protected-access
        directory, evidence, _, prepared = self.run_case(config={
            'application_worker_processes': 2, 'application_worker_cpu': 1.5,
            'frequency': 2, 'duration': 1})
        (directory/'experiment_lock.json').write_bytes(prepared.serialized)
        runtime.finalize_result(SimpleNamespace(run_id='pair-processes', directory=directory,
            lock_sha256=hashlib.sha256(prepared.serialized).hexdigest(),
            phase_completed='benchmark', benchmark=evidence, cleanup='verified',
            primary_failure=None, teardown_failure=None))
        result = load_result_bundle(directory)
        analysis = load_project('fastcontinuum-2023')
        _, metadata, _ = analysis.read_measurements(directory)
        protocol = {key: result[key] for key in
                    ('resolved_inputs', 'placements', 'observed_images')}
        protocol.update({key: metadata[key] for key in
                         ('expected_component_counts', 'configured_demand')})
        protocol['worker_processes'] = 2
        selected = {'directory': directory.name, 'run_id': result['run_id'], 'producers': {},
            'result_sha256': hashlib.sha256((directory/'result.json').read_bytes()).hexdigest(),
            'evidence': {}}
        bound = {'run_id': result['run_id'], 'result_sha256': selected['result_sha256'],
                 'lock_sha256': result['lock_sha256'], 'protocol': protocol}
        case = {'target': {'frequency_hz': 2, 'publishers': 1, 'workers': 1}}
        with mock.patch.object(analysis, 'pinned_json', return_value=bound), \
                mock.patch.object(analysis, 'producer_binding', return_value={}):
            self.assertEqual(analysis._run(directory.parent, selected, protocol, [], case)
                             ['series'], metadata['series'])
            for invalid in (1, True, 2.0):
                protocol['worker_processes'] = invalid
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'process'):
                    analysis._run(directory.parent, selected, protocol, [], case)

    def test_multiple_pairs_start_before_wait_and_collect_native_measurements(self):
        """The real executor preserves each configured pair and all native artifacts."""
        from modules.benchmarks.image_classification import paired_group_runtime
        for count in (2, 4, 10):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as temporary:
                prepared = prepared_pair(pairs=count, config={
                    'application_worker_processes': 2, 'application_worker_cpu': 1.5}
                    if count == 2 else None)
                network = prepared.experiment.infrastructure.network
                changed = replace(prepared.experiment, infrastructure=replace(
                    prepared.experiment.infrastructure, network=replace(network, endpoint_pairs=tuple(
                        replace(pair, second_vm_id=2 * count + 1 - pair.first_vm_id)
                        for pair in network.endpoint_pairs))))
                prepared = prepare_lock(changed)
                options = dict(prepared.experiment.benchmark.config, frequency=2, duration=1)
                experiment = replace(prepared.experiment, benchmark=replace(
                    prepared.experiment.benchmark, config=options))
                prepared = prepare_lock(experiment)
                deployment, staged, forwards = deployment_inputs(prepared)
                roles = {vm.vm_id: 'publisher' if vm.vm_id <= count else 'subscriber'
                         for vm in experiment.infrastructure.resources}
                transcript = DockerTranscript(staged, roles=roles)
                directory = Path(temporary) / ('b' * 32)
                directory.mkdir(mode=0o700)
                with mock.patch.object(paired, 'capture', side_effect=transcript.capture), \
                     mock.patch.object(paired.time, 'sleep'):
                    evidence = runtime.run_benchmark(experiment, prepared.plan, deployment, None,
                                                     staged, forwards, directory)
                self.assertEqual(evidence.status, 'succeeded', evidence.detail)
                self.assertEqual(evidence.counts['subscriber.processed'], count * 2)
                self.assertEqual(evidence.cleanup, 'succeeded')
                self.assertEqual(transcript.records, {})
                groups = tuple((vm + count, count + 1 - vm) for vm in range(1, count + 1))
                self.assertEqual(set(evidence.artifacts),
                                 set(paired_group_runtime.expected_roles(groups)))
                starts = [vm for vm, args in transcript.commands
                          if args[1:3] == ['container', 'start']]
                self.assertEqual(starts, [*range(count + 1, 2 * count + 1),
                                         *range(count, 0, -1)])
                metadata = json.loads((directory / evidence.artifacts['measurement.json'])
                                      .read_bytes())
                self.assertEqual(set(metadata['components']),
                                 {f'{role}.{vm}' for vm, role in roles.items()})
                (directory / 'experiment_lock.json').write_bytes(prepared.serialized)
                completion = SimpleNamespace(run_id='group-pair', directory=directory,
                    lock_sha256=hashlib.sha256(prepared.serialized).hexdigest(),
                    phase_completed='benchmark', benchmark=evidence, cleanup='verified',
                    primary_failure=None, teardown_failure=None)
                runtime.finalize_result(completion)
                moved = directory.parent / 'moved'
                shutil.copytree(directory, moved)
                result = load_result_bundle(moved)
                self.assertTrue(result['acceptance']['passed'])
                analysis = load_project('fastcontinuum-2023')
                _, replayed, rows = analysis.read_measurements(moved)
                self.assertEqual(len(rows), 10 * count)
                protocol = {key: result[key] for key in
                            ('resolved_inputs', 'placements', 'observed_images')}
                protocol.update({key: replayed[key] for key in
                                 ('expected_component_counts', 'configured_demand')})
                if count == 2:
                    protocol['worker_processes'] = 4
                selected = {'directory': 'moved', 'run_id': result['run_id'], 'producers': {},
                            'result_sha256': hashlib.sha256((moved / 'result.json').read_bytes())
                            .hexdigest(), 'evidence': {}}
                bound = {'run_id': result['run_id'], 'result_sha256': selected['result_sha256'],
                         'lock_sha256': result['lock_sha256'], 'protocol': protocol}
                with mock.patch.object(analysis, 'pinned_json', return_value=bound), \
                     mock.patch.object(analysis, 'producer_binding', return_value={}):
                    observed = analysis._run(moved.parent, selected, protocol, [], {
                        'target': {'frequency_hz': 2, 'publishers': count, 'workers': count}})
                    if count == 2:
                        protocol['worker_processes'] = 2
                        with self.assertRaisesRegex(ValueError, 'process'):
                            analysis._run(moved.parent, selected, protocol, [], {
                                'target': {'frequency_hz': 2, 'publishers': count,
                                           'workers': count}})
                        protocol['worker_processes'] = 4
                self.assertEqual(observed['series'], replayed['series'])
                if count == 2:
                    group_path = moved / evidence.artifacts['groups.json']
                    mutated = json.loads(group_path.read_bytes())
                    del mutated['backend']
                    mutated['groups'] = [{'worker_vm_id': 3, 'publisher_vm_ids': [1]},
                                         {'worker_vm_id': 4, 'publisher_vm_ids': [2]}]
                    raw = json.dumps(mutated).encode()
                    group_path.write_bytes(raw)
                    result['artifacts']['groups.json'].update(
                        size=len(raw), sha256='sha256:' + hashlib.sha256(raw).hexdigest())
                    (moved / 'result.json').write_text(json.dumps(result), encoding='utf-8')
                    selected['result_sha256'] = hashlib.sha256((moved / 'result.json')
                                                               .read_bytes()).hexdigest()
                    bound['result_sha256'] = selected['result_sha256']
                    with mock.patch.object(analysis, 'pinned_json', return_value=bound), \
                         self.assertRaisesRegex(ValueError, 'backend differs'):
                        analysis._run(moved.parent, selected, protocol, [], {
                            'target': {'frequency_hz': 2, 'publishers': count, 'workers': count}})
                (moved / evidence.artifacts[f'pair.{count + 1}.subscriber.inspect.json']).unlink()
                with self.assertRaises(ValueError):
                    load_result_bundle(moved)

    def test_group_failure_collects_and_cleans_every_owned_pair(self):
        """A failed publisher start cannot skip another prepared pair's cleanup."""
        prepared = prepared_pair(pairs=2)
        deployment, staged, forwards = deployment_inputs(prepared)
        roles = {1: 'publisher', 2: 'publisher', 3: 'subscriber', 4: 'subscriber'}
        transcript = DockerTranscript(staged, roles=roles, failure='publisher.container start')
        collect = paired._Run.collect
        def collect_with_secondary(run):
            errors = collect(run)
            return [*errors, 'secondary collection failure'] if run.artifact_prefix == 'pair.3' \
                else errors
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / ('c' * 32)
            directory.mkdir()
            with mock.patch.object(paired, 'capture', side_effect=transcript.capture), \
                 mock.patch.object(paired._Run, 'collect', collect_with_secondary), \
                 self.assertRaises(BenchmarkFailure) as failure:
                runtime.run_benchmark(prepared.experiment, prepared.plan, deployment, None,
                                      staged, forwards, directory)
            evidence = failure.exception.evidence
            self.assertEqual(evidence.status, 'execution_failed')
            self.assertIn('VM 1: docker container start exited 1', evidence.detail)
            self.assertTrue(any('secondary collection failure' in note
                                for note in failure.exception.__cause__.__notes__))
            self.assertEqual(evidence.cleanup, 'succeeded')
            self.assertEqual(transcript.records, {})
            for worker in (3, 4):
                self.assertIn(f'pair.{worker}.subscriber.inspect.json', evidence.artifacts)
                self.assertIn(f'pair.{worker}.kernel_resources.json', evidence.artifacts)
            self.assertIn('measurement.json', evidence.artifacts)

    def test_group_early_failure_preserves_expected_pair_obligations(self):
        """Authenticated closed inputs require every pair even before benchmark entry."""
        prepared = prepared_pair(pairs=2)
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / 'experiment_lock.json').write_bytes(prepared.serialized)
            completion = SimpleNamespace(run_id='before-group', directory=directory,
                lock_sha256=hashlib.sha256(prepared.serialized).hexdigest(),
                phase_completed='software', benchmark=None, cleanup='verified',
                primary_failure=RuntimeError('before benchmark'), teardown_failure=None)
            result = load_result_bundle(runtime.finalize_result(completion).parent)
            self.assertFalse(result['acceptance']['passed'])
            self.assertIn('pair.3.publisher.1.created.json', result['expected_artifact_roles'])
            self.assertIn('pair.4.publisher.2.created.json', result['expected_artifact_roles'])

    def test_native_pair_readiness_counts_resources_and_cleanup(self):
        """Successful Docker evidence is complete and ordered after subscriber readiness."""
        directory, evidence, transcript, _prepared = self.run_case()
        self.assertEqual(evidence.status, "succeeded", evidence.detail)
        self.assertEqual(evidence.cleanup, "succeeded")
        self.assertEqual(evidence.counts["subscriber.processed"], 2)
        self.assertEqual(evidence.counts["publisher.1.received"], 2)
        self.assertEqual({(row["role"], row["vm_id"]) for row in evidence.placements},
                         {("subscriber", 2), ("publisher", 1)})
        self.assertEqual(transcript.records, {})
        starts = [(vm, args) for vm, args in transcript.commands
                  if args[1:3] == ["container", "start"]]
        self.assertEqual([vm for vm, _ in starts], [2, 1])
        publisher_start = transcript.commands.index(starts[1])
        self.assertTrue(any(vm == 2 and args[1:3] == ["container", "logs"]
                            for vm, args in transcript.commands[:publisher_start]))
        self.assertFalse(any("kubectl" in args or "crictl" in args
                             for _, args in transcript.commands))
        self.assertEqual(set(evidence.artifacts), set(paired.expected_roles(1)))
        metadata = json.loads((directory / evidence.artifacts["measurement.json"]).read_bytes())
        self.assertEqual(metadata["components"]["subscriber"]["native_format"], "docker")

    def test_native_failures_preserve_evidence_and_attempt_both_cleanup(self):
        """Independent workload and collection failures still reach both cleanups."""
        for failure in ("subscriber.image pull", "publisher.container create",
                        "publisher.container start", "readiness", "exit", "oom", "restart",
                        "policy", "counts", "running", "subscriber.container logs"):
            with self.subTest(failure=failure):
                _directory, evidence, transcript, _prepared = self.run_case(failure)
                self.assertNotEqual(evidence.status, "succeeded")
                self.assertIn("commands.jsonl", evidence.artifacts)
                self.assertIn("measurement.json", evidence.artifacts)
                self.assertEqual(transcript.records, {})
                if failure == "readiness":
                    self.assertEqual(evidence.status, "readiness_timeout")
                if failure == "running":
                    self.assertIn("completion timed out", evidence.detail)

    def test_full_sixty_record_pair_matches_configured_completion_counts(self):
        """The first physical case's configured 60 records require all actual series."""
        _directory, evidence, transcript, _prepared = self.run_case(count=60)
        self.assertEqual(evidence.status, "succeeded", evidence.detail)
        for key in ("subscriber.processed", "publisher.1.sent", "publisher.1.received",
                    "publisher.1.preparation_samples", "subscriber.one_way_valid"):
            self.assertEqual(evidence.counts[key], 60)
        self.assertEqual(transcript.records, {})

    def test_pair_forward_admission_rejects_wrong_and_missing_guests(self):
        """Exact native identities cannot be replaced by a partial or foreign forwarding set."""
        prepared = prepared_pair()
        deployment, staged, forwards = deployment_inputs(prepared)
        owner, _worker, _publisher, declarations, _options = paired.planned_scope(
            prepared.experiment, prepared.plan,
        )
        for guests in (forwards.guests[:1], (*forwards.guests, forwards.guests[0]),
                       (SimpleNamespace(vm_id=1, ip="192.0.2.99"), forwards.guests[1])):
            with self.subTest(guests=guests), self.assertRaises(ValueError):
                runtime._bound_images(  # pylint: disable=protected-access
                                      prepared.experiment, prepared.plan, deployment, staged,
                                      SimpleNamespace(guests=guests, registry=forwards.registry),
                                      owner, declarations)

    def test_finite_jammy_pair_preserves_unobserved_points_without_false_resource_pass(self):
        """The normal executor collects both participant obligations after clean early exits."""
        directory, evidence, _transcript, _prepared = self.run_case(guest_release='22.04')
        self.assertEqual(evidence.status, 'succeeded')
        kernel = json.loads((directory / evidence.artifacts['kernel_resources.json']).read_bytes())
        self.assertEqual(kernel['status'], 'incomplete')
        self.assertEqual(set(kernel['samples']), {'subscriber', 'publisher.1'})
        self.assertTrue(all(row['status'] == 'unobserved' for row in kernel['samples'].values()))

    def test_failed_removal_leaves_peer_cleanup_intact(self):
        """A daemon refusal on one VM must remain visible after cleaning the other."""
        _directory, evidence, transcript, _prepared = self.run_case("subscriber.container rm")
        self.assertEqual(evidence.cleanup, "failed")
        self.assertIn("container rm", evidence.cleanup_detail)
        self.assertEqual(set(transcript.records), {2})

    def test_foreign_identity_blocks_removal_but_other_owned_container_is_cleaned(self):
        """An ownership mismatch blocks deletion of that identity only."""
        _directory, evidence, transcript, _prepared = self.run_case("foreign")
        self.assertEqual(evidence.cleanup, "failed")
        self.assertEqual(set(transcript.records), {2})
        removals = [vm for vm, args in transcript.commands if args[1:3] == ["container", "rm"]]
        self.assertEqual(removals, [1])

    def test_prebenchmark_failure_finalizer_selects_backend_from_authenticated_lock(self):
        """Missing workload evidence still reports the actual selected Docker obligations."""
        directory, _evidence, _transcript, prepared = self.run_case()
        (directory / "experiment_lock.json").write_bytes(prepared.serialized)
        completion = SimpleNamespace(
            run_id="pair-before-benchmark", directory=directory,
            lock_sha256=hashlib.sha256(prepared.serialized).hexdigest(),
            phase_completed="software", benchmark=None, cleanup="verified",
            primary_failure=RuntimeError("before benchmark"), teardown_failure=None,
        )
        result = load_result_bundle(runtime.finalize_result(completion).parent)
        self.assertIn("publisher.1.created.json", result["expected_artifact_roles"])
        self.assertNotIn("job.created.json", result["expected_artifact_roles"])
        self.assertFalse(result["acceptance"]["passed"])

    def test_relocated_result_keeps_native_required_artifacts(self):
        """A moved bundle verifies offline and rejects a missing required native observation."""
        directory, evidence, _transcript, prepared = self.run_case()
        lock = prepared.serialized
        (directory / "experiment_lock.json").write_bytes(lock)
        completion = SimpleNamespace(
            run_id="pair-1", directory=directory, lock_sha256=hashlib.sha256(lock).hexdigest(),
            phase_completed="benchmark", benchmark=evidence, cleanup="verified",
            primary_failure=None, teardown_failure=None,
        )
        runtime.finalize_result(completion)
        moved = directory.parent / "moved"
        shutil.copytree(directory, moved)
        result = load_result_bundle(moved)
        self.assertTrue(result["acceptance"]["passed"])
        self.assertIn("subscriber.created.json", result["expected_artifact_roles"])
        self.assertNotIn("subscriber.cri", result["expected_artifact_roles"])
        (moved / evidence.artifacts["subscriber.inspect.json"]).unlink()
        with self.assertRaises(ValueError):
            load_result_bundle(moved)
