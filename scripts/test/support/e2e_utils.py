"""Discover composed experiments and verify current runner receipts and artifacts."""

import csv
import fnmatch
import hashlib
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Dict, List, Optional
from uuid import UUID

from input.configuration import validation_utils
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.yaml_io import load_yaml_source


# Child order and the three retained legs are part of the operational contract.
OPERATIONAL_CASES = {
    "infra_one_vm": ("configs/experiments/smoke/infra_one_vm.yaml",),
    "software_k8s_two_vm": ("configs/experiments/smoke/software_k8s_two_vm.yaml",),
    "network_netperf_two_vm": ("configs/experiments/smoke/network_netperf_two_vm.yaml",),
    "benchmark_k8s_resume": (
        "configs/experiments/benchmark_smoke/01_infra_k8s_three_vm.yaml",
        "configs/experiments/benchmark_smoke/02_software_k8s_three_vm.yaml",
        "configs/experiments/benchmark_smoke/03_application_k8s_image_classification.yaml",
    ),
}


_ROOT = Path(__file__).resolve().parents[3]
NETWORK_CASE = _ROOT / "configs/experiments/network_validation/bench_net_4g.yaml"
MONITORING_CASE = _ROOT / "configs/experiments/parity/qemu_k8s_nobench/09_kubernetes_nobench.yaml"
FIXED_SUITES = {
    "benchmark_smoke": tuple(_ROOT / path for path in OPERATIONAL_CASES["benchmark_k8s_resume"]),
    "network_validation": (NETWORK_CASE,),
    "qemu_k8s_nobench_parity": (MONITORING_CASE,),
}


def is_operational_case(path):
    """Identify the six maintained public operational selections, not private copies."""
    return Path(path).resolve() in {
        _ROOT / name for cases in OPERATIONAL_CASES.values() for name in cases
    }


def prepare_canonical_case(config_path, run_id, *, output_dir=None, base_path=None,
                           middle_ip=None, middle_ip_base=None,
                           external_physical_machines=None, delete_on_exit=False):
    """Prepare one ordinary composed case without rewriting operator inputs."""
    # pylint: disable=import-outside-toplevel
    from input.configuration.resolved_lock import prepare_lock
    from modules.pilot_execution import prepare_invocation

    source = Path(config_path).expanduser().resolve(strict=True)
    prepared = prepare_lock(resolve_experiment(source))
    experiment = prepared.experiment
    if not re.fullmatch('[0-9a-f]{32}', run_id) or UUID(hex=run_id).version != 4:
        raise ValueError('canonical runner requires a fresh UUID4')
    _assert_canonical_options(experiment, base_path=base_path, middle_ip=middle_ip,
        middle_ip_base=middle_ip_base, external_physical_machines=external_physical_machines,
        delete_on_exit=delete_on_exit)
    admission = prepare_invocation(experiment, prepared=prepared, output_dir=output_dir,
                                    repo_root=_ROOT)
    if os.path.lexists(admission.evidence_root/run_id):
        raise ValueError('canonical runner invocation evidence already exists')
    context = {'prepared': prepared, 'invocation': admission, 'run_id': run_id,
               'lock_sha256': 'sha256:'+hashlib.sha256(prepared.serialized).hexdigest()}
    if experiment.run.required_prior_phase is not None:
        # The runtime compares these same bytes again inside its retained guest guard.
        from modules.infrastructure.qemu.phase_attempt import _private_bytes
        raw = _private_bytes(admission.base_path / '.continuum/state.json')
        context['expected_state_sha256'] = 'sha256:'+hashlib.sha256(raw).hexdigest()
    return context


def _assert_canonical_options(experiment, *, base_path=None, middle_ip=None,
                              middle_ip_base=None, external_physical_machines=None,
                              delete_on_exit=False):
    """Treat runner flags as assertions on every selected composed input."""
    options = experiment.provider.config
    ip = options['ip']
    assertions = (
        (base_path is None or str(Path(base_path).expanduser()) == options['base_path']),
        (middle_ip is None or middle_ip == ip['middle']),
        (middle_ip_base is None or middle_ip_base == ip['middle_base']),
        (not delete_on_exit or options['delete_on_exit'] is True),
    )
    if external_physical_machines is not None:
        external = tuple(item.strip() for item in external_physical_machines.split(',')
                         if item.strip())
        assertions += (external == tuple(options['external_physical_machines']),)
    if not all(assertions):
        raise ValueError('canonical runner flags must equal admitted inputs; no overrides')


def detect_canonical_success(stdout, stderr, exit_code, context):
    """Check only this child's explicit receipt, exact lock and portable evidence."""
    # Only the admitted path needs the coordinator and portable receipt readers.
    # pylint: disable=import-outside-toplevel
    from input.configuration.resolved_lock import load_lock, prepare_lock
    from modules.benchmarks.result_bundle import load_result_bundle
    from modules.pilot_execution import read_fresh_phase_result, read_retained_phase_result
    from modules.infrastructure.qemu.phase_attempt import _private_bytes

    del stderr  # The actual exit code and structured receipts remain authoritative.
    prepared = context['prepared']
    benchmark = prepared.experiment.benchmark
    basename = 'result.json' if 'benchmark' in prepared.plan.targets else 'phase_leg.json'
    if (prepared.experiment.run.prepare_for_resume
        or prepared.experiment.run.targets == ('software',)):
        basename = 'retained_leg.json'
    expected = context['invocation'].evidence_root/context['run_id']/basename
    binding = {'execution_contract': 'canonical-v3', 'run_id': context['run_id'],
               'lock_sha256': context['lock_sha256'], 'receipt_path': str(expected)}
    try:
        if context['lock_sha256'] != 'sha256:'+hashlib.sha256(prepared.serialized).hexdigest():
            raise ValueError('canonical handoff lock differs from prepared inputs')
        # The CLI's protocol is one bare explicit receipt path, not log-prefix extraction.
        paths = [line for line in stdout.splitlines() if line.startswith('/')
                 and Path(line).name in ('result.json', 'phase_leg.json', 'retained_leg.json')]
        if paths != [str(expected)]:
            raise ValueError('missing, ambiguous or wrong current-invocation receipt path')
        if expected.resolve(strict=True) != expected:
            raise ValueError('canonical receipt path contains a symlink')
        root_info = expected.parent.stat()
        if root_info.st_uid != os.geteuid() or root_info.st_mode & 0o777 != 0o700:
            raise ValueError('canonical invocation directory is not owner-private')
        raw = _private_bytes(expected)
        binding['receipt_sha256'] = 'sha256:'+hashlib.sha256(raw).hexdigest()
        if exit_code != 0:
            return False, f'Exit code {exit_code} (expected 0)', binding
        if _stdout_has_fatal_ansible_failure(stdout):
            return False, 'Ansible reported FAILED in stdout despite exit_code=0', binding
        if basename == 'phase_leg.json':
            receipt = read_fresh_phase_result(expected.parent, prepared, run_id=context['run_id'])
            binding['deployment_state'] = receipt['deployment_state']
            network = prepared.experiment.infrastructure.network
            if (context.get('success_detection', {}).get('canonical_network_validation', True)
                and (network.emulation or prepared.experiment.provider.config.get('netperf'))):
                check_phase_network(expected.parent, prepared)
        elif basename == 'retained_leg.json':
            receipt = read_retained_phase_result(expected.parent, prepared, run_id=context['run_id'])
            binding['deployment_state'] = receipt['deployment_state']
        else:
            receipt = load_result_bundle(expected.parent)
            lock = receipt['artifacts'].get('experiment.lock', {})
            if (lock.get('path') != 'experiment_lock.json'
                or lock.get('sha256') != context['lock_sha256']):
                raise ValueError('portable result lacks the exact expected lock artifact')
            actual, _plan = load_lock(expected.parent/'experiment_lock.json')
            if prepare_lock(actual).serialized != prepared.serialized:
                raise ValueError('portable result lock differs from the prepared case')
            delete = prepared.experiment.provider.config['delete_on_exit']
            valid = (
                receipt['run_id'] == str(UUID(hex=context['run_id'])),
                receipt['lock_sha256'] == context['lock_sha256'],
                benchmark is not None and receipt['procedure_id'] == benchmark.descriptor.name,
                receipt['acceptance']['passed'] is True,
                receipt['outcome']['status'] == 'succeeded',
                receipt['workload_cleanup']['status'] == 'succeeded',
                receipt['deployment_teardown']['requested'] is delete,
                receipt['deployment_teardown']['status']
                == ('succeeded' if delete else 'not_requested'),
            )
            if not all(valid):
                raise ValueError('portable outcome, identity, artifacts or cleanup failed')
            criteria = context.get('success_detection', {})
            if 'canonical_classification_latency_max_ms' in criteria:
                _canonical_classification_metrics(expected.parent, prepared, receipt,
                    criteria['canonical_classification_latency_max_ms'])
        return True, 'Success: canonical invocation receipt and exact lock verified', binding
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        if exit_code != 0:
            binding['evidence_error'] = str(error)
            return False, f'Exit code {exit_code} (expected 0)', binding
        return False, 'Canonical evidence failed: '+str(error), binding


def check_phase_network(directory, prepared):
    """Check phase observations against their saved deployment and plan."""
    report = json.loads((directory / 'network_validation.json').read_bytes())
    state = json.loads((directory / 'deployment_state.json').read_bytes())
    check_network_observations(prepared, report, state['guests'])


def check_network_observations(prepared, report, guests):
    """Compare native phase or benchmark observations with the exact plan, without probes."""
    from dataclasses import asdict  # pylint: disable=import-outside-toplevel
    from infrastructure.directed_links import (
        NetperfObservation, collect_observations, plan_netperf, plan_static_links, render_tc,
    )
    from modules.infrastructure.qemu.deployment_state import GuestAllocation
    from modules.infrastructure.qemu.tc_policy import compare

    if (not validation_utils.is_int(report.get('schema_version')) or report['schema_version'] != 1
        or report.get('status') != 'complete'):
        raise ValueError('network report is incomplete')
    allocations = tuple(GuestAllocation(**{key: guest[key] for key in
                        ('vm_id', 'owner_id', 'name', 'ip')}) for guest in guests)
    infrastructure = prepared.experiment.infrastructure
    links = plan_static_links(infrastructure.network, infrastructure.resources, allocations,
                              endpoint_pairs=infrastructure.network.endpoint_pairs)
    plain = lambda rows: json.loads(json.dumps([asdict(row) for row in rows], default=str))
    if (report['bindings'] != guests or report['allocations'] != plain(allocations)
        or report['links'] != plain(links)):
        raise ValueError('network observations differ from bound guests or directed plan')
    interfaces = {int(key): value for key, value in report['interfaces'].items()}
    commands = render_tc(links, interfaces)
    expected_status = 'passed_selected_policy_fields' if commands else 'not_applicable_no_shaped_links'
    if report['effective_tc_comparison'] != expected_status:
        raise ValueError('network report lacks selected traffic-control policy validation')
    for vm_id, argv in commands.items():
        native = report['native_tc'][str(vm_id)]
        if json.loads(native['raw']) != native['data']:
            raise ValueError('network native traffic-control raw/parsed observations differ')
        fields = compare(argv, interfaces[vm_id], native['data'],
                         report['effective_tc'][str(vm_id)]['filter']['raw'])
        if json.loads(json.dumps(fields)) != report['effective_tc_fields'][str(vm_id)]:
            raise ValueError('network selected policy fields differ from native observations')
    if prepared.experiment.provider.config.get('netperf'):
        probes = plan_netperf(links)
        observations = tuple(NetperfObservation(**row) for row in report['observations'])
        if (report['probes'] != plain(probes)
            or report['measurements'] != plain(collect_observations(probes, observations))):
            raise ValueError('network measurements differ from exact native probe observations')
    return links


def validate_latency_limit(maximum):
    """Check the millisecond limit before launch and during saved evidence verification."""
    if not validation_utils.is_float_representable_number(maximum) or maximum <= 0:
        raise ValueError('classification latency limit must be a positive finite number')


def _canonical_classification_metrics(directory, prepared, receipt, maximum):
    """Re-extract the existing bound native samples; apply the historical RTT bound."""
    from io import StringIO  # pylint: disable=import-outside-toplevel
    from modules.benchmarks.image_classification.measurements import extract

    validate_latency_limit(maximum)
    if prepared.experiment.benchmark.descriptor.name != 'image_classification':
        raise ValueError('invalid canonical classification latency criterion')
    artifacts = receipt['artifacts']
    def artifact(role):
        return directory / artifacts[role]['path']
    metadata = json.loads(artifact('measurement.json').read_bytes())
    options = prepared.experiment.benchmark.config
    expected = options['frequency'] * options['duration']
    publishers = sorted(vm.vm_id for vm in prepared.experiment.infrastructure.resources
                        if vm.tier == 'endpoint')
    counts = {'subscriber': expected * len(publishers),
              **{f'publisher.{vm}': expected for vm in publishers}}
    demand = {'frequency_hz_per_publisher': options['frequency'],
              'duration_seconds': options['duration'], 'publisher_count': len(publishers),
              'kind': 'configured_nominal_demand_not_observed_offer_rate'}
    components = []
    paths = {value['path'] for value in artifacts.values()}
    # Reproduce the writer's subscriber-first, numeric-publisher order. JSON
    # sorts the component keys, but the CSV preserves the writer's row order.
    for name in counts:
        item = metadata['components'][name]
        if item['artifact'] not in paths or item['image'] not in receipt['observed_images']:
            raise ValueError('measurement native stream or image is not bundle-bound')
        components.append({key: item[key] for key in
                           ('role', 'vm_id', 'container_id', 'image', 'artifact')}
                          | {'format': item['native_format'],
                             'raw': (directory / item['artifact']).read_bytes()})
    samples, extracted, _optional = extract(components, counts, configured_demand=demand)
    if (samples != artifact('samples.csv').read_bytes() or extracted != metadata
        or metadata['unavailable_components']):
        raise ValueError('classification samples differ from native extraction or configured demand')
    rows = list(csv.DictReader(StringIO(samples.decode('utf-8'))))
    required = {'subscriber.service': counts['subscriber'],
                'subscriber.one_way': counts['subscriber'],
                **{f'publisher.{vm}.{metric}': expected for vm in publishers
                   for metric in ('payload', 'preparation', 'source_stamp_reply')}}
    for name, count in required.items():
        series = metadata['series'][name]
        if series['raw_count'] != count or series['expected_count'] != count:
            raise ValueError('classification series differs from configured raw count: '+name)
        component, _separator, metric = name.rpartition('.')
        invalid = [row for row in rows if row['component'] == component
                   and row['metric'] == metric and row['valid'] != 'True']
        cross_clock_only = (name == 'subscriber.one_way' and invalid
                            and series.get('unavailable_reason') == 'excluded_records'
                            and all(row['exclusion_reason'] == 'negative_cross_clock'
                                    and int(row['raw_value']) < 0 for row in invalid))
        if not series['complete'] and not cross_clock_only:
            raise ValueError('classification required native series is unavailable: '+name)
    for vm_id in publishers:
        values = [float(row['raw_value']) / 1e6 for row in rows
                  if row['component'] == f'publisher.{vm_id}' and row['metric'] == 'source_stamp_reply'
                  and row['valid'] == 'True' and row['retained_by_historical_trim'] == 'True']
        if not values or any(not math.isfinite(value) or not 0 <= value <= maximum
                             for value in values):
            raise ValueError('classification publisher round-trip samples violate latency bound')
        mean = sum(values) / len(values)
        reported = receipt['metrics'].get(f'publisher.{vm_id}.latency_avg')
        if (isinstance(reported, bool) or not isinstance(reported, (int, float))
            or not math.isfinite(reported) or not math.isclose(reported, mean, rel_tol=1e-12)):
            raise ValueError('classification latency metric differs from native samples')


def discover_config_files(
    directories: List[str],
    exclude_patterns: List[str],
    manifest: Optional[Dict] = None,
    provider: Optional[str] = None,
) -> List[str]:
    """Return unique, ordered YAML selections with the original manifest path spelling."""
    filters = manifest or {}
    include = filters.get("include", [])
    exclude = [*exclude_patterns, *filters.get("exclude", [])]

    def matches(path, patterns):
        name = os.path.basename(path)
        return any(fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(name, pat) for pat in patterns)

    files = set()
    for directory in directories:
        for root, _, names in os.walk(directory):
            for name in names:
                if not name.endswith((".yaml", ".yml")):
                    continue
                path = os.path.join(root, name)
                if (not include or matches(path, include)) and not matches(path, exclude):
                    files.add(path)

    # A broken selected input must stop the run, even if a different case matches.
    return [path for path in sorted(files)
            if not provider or matches_provider(path, provider, manifest)]


def matches_provider(path, provider, manifest=None):
    """Match the composed experiment the runner would execute, including private mappings."""
    if manifest and manifest.get("experiments"):
        path = canonical_case_mapping(path, manifest)["experiment"]
    return resolve_experiment(Path(path)).provider.descriptor.name == provider


def _stdout_has_fatal_ansible_failure(stdout: str) -> bool:
    """Return whether stdout contains a final Ansible failure, not retry noise."""
    if "Ansible playbook reported FAILED!" in stdout:
        return True
    if re.search(r"(?m)^fatal: \[[^\]]+\]: FAILED!", stdout):
        return True
    if re.search(r"(?m)\bfailed=[1-9][0-9]*\b", stdout):
        return True
    return "non-zero return code" in stdout


def classify_test_failure(result: Dict) -> Optional[str]:
    """Classify a failed test result into a stable debugging bucket."""
    if result.get("success", False):
        return None

    if result.get("timed_out", False):
        return "timeout"

    detail = str(result.get("error") or result.get("success_reason") or "")
    if detail.startswith("Failed to parse config:"):
        return "parse_failure"
    if detail.startswith("Failed to execute test:"):
        return "runner_failure"
    if detail.startswith("Exit code "):
        return "nonzero_exit"
    if "Ansible reported FAILED" in detail:
        return "ansible_failure"
    return "runtime_failure"


def artifact_stem(config_path: str) -> str:
    """Return a filesystem-safe stem for one test result artifact directory."""
    stem = Path(config_path).stem
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._")
    return safe or "test"


def save_test_results(results: List[Dict], output_dir: str) -> str:
    """Save test results to JSON file.

    Args:
        results: List of test result dictionaries
        output_dir: Directory to save results in

    Returns:
        Path to saved results file
    """
    os.makedirs(output_dir, exist_ok=True)

    timestamp = time.strftime("%Y-%m-%d_%H-%M-%S", time.gmtime())
    results_file = os.path.join(output_dir, f"test_results_{timestamp}.json")
    artifacts_dir = os.path.join(output_dir, f"test_results_{timestamp}")
    os.makedirs(artifacts_dir, exist_ok=False)

    serialized_results = []
    for index, result in enumerate(results, 1):
        serialized = dict(result)
        serialized["failure_class"] = classify_test_failure(serialized)

        artifact_name = "%02d_%s" % (
            index,
            artifact_stem(serialized.get("config_path", "")),
        )
        result_dir = os.path.join(artifacts_dir, artifact_name)
        os.makedirs(result_dir, exist_ok=True)

        stdout_path = os.path.join(result_dir, "stdout.txt")
        stderr_path = os.path.join(result_dir, "stderr.txt")
        metadata_path = os.path.join(result_dir, "metadata.json")

        with open(stdout_path, "w", encoding="utf-8") as filep:
            filep.write(serialized.get("stdout", ""))
        with open(stderr_path, "w", encoding="utf-8") as filep:
            filep.write(serialized.get("stderr", ""))

        metadata_payload = dict(serialized)
        metadata_payload["stdout_artifact"] = stdout_path
        metadata_payload["stderr_artifact"] = stderr_path
        with open(metadata_path, "w", encoding="utf-8") as filep:
            json.dump(metadata_payload, filep, indent=2)
            filep.write("\n")

        serialized["stdout_artifact"] = stdout_path
        serialized["stderr_artifact"] = stderr_path
        serialized["metadata_artifact"] = metadata_path
        serialized_results.append(serialized)

    with open(results_file, "x", encoding="utf-8") as f:
        json.dump(
            {
                "timestamp": timestamp,
                "total_tests": len(results),
                "passed": sum(1 for r in results if r.get("success", False)),
                "failed": sum(1 for r in results if not r.get("success", False)),
                "artifacts_dir": artifacts_dir,
                "results": serialized_results,
            },
            f,
            indent=2,
        )
        f.write("\n")

    return results_file


def load_test_manifest(manifest_path: str) -> Dict:
    """Load an explicit manifest with unambiguous selection and private experiment keys."""

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate manifest key: '+key)
            result[key] = value
        return result

    with open(manifest_path, encoding='utf-8') as stream:
        manifest = json.load(stream, object_pairs_hook=pairs)
    if not isinstance(manifest, dict) or set(manifest) - {'include', 'exclude', 'experiments'}:
        raise ValueError('manifest must contain only include, exclude and experiments')
    for name in ('include', 'exclude'):
        values = manifest.get(name, [])
        if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
            raise ValueError('manifest '+name+' must be a list of nonempty patterns')
    admissions = manifest.get('experiments', {})
    if not isinstance(admissions, dict):
        raise ValueError('manifest experiments must be an explicit case mapping')
    for selection, entry in admissions.items():
        if (not isinstance(selection, str) or not selection
            or not isinstance(entry, dict) or set(entry) != {'experiment'}
            or any(not isinstance(v, str) or not Path(v).is_absolute() for v in entry.values())):
            raise ValueError('manifest experiments require exact experiment absolute paths')
    return manifest


def _case_protocol(source):
    """Compare the exact validated experiment bytes, allowing only profile and image locators."""
    document, digest = load_yaml_source(source.path)
    if source.sha256 != digest:
        raise ValueError(f"{source.path} changed during case selection")
    document.pop('use')
    document.get('benchmark', {}).get('config', {}).pop('image_pins', None)
    return document


def _software_roster(experiment, case):
    # The monitoring case already specifies the complete stock and Flannel identities.
    varying = () if case == MONITORING_CASE else ('image_pins', 'flannel_manifest_sha256')
    return [(item.id, item.descriptor.name, item.assigned_vm_ids,
             {key: value for key, value in item.config.items() if key not in varying})
            for item in experiment.software]


def canonical_case_mapping(selection, manifest, *, historical=False, for_launch=False):
    """Bind a selected public case to an equivalent explicit operator copy."""
    from input.configuration.image_requirements import expected_source_manifest_digest

    entries = manifest.get('experiments', {}) if manifest else {}
    key = Path(selection).as_posix()
    entry = entries.get(key)
    # Saved runs keep their original binding. Standalone launches need a private workspace.
    case = Path(selection).resolve() if for_launch else None
    if case in (NETWORK_CASE, MONITORING_CASE) and (
            entry is None or Path(entry['experiment']).resolve() == case):
        raise ValueError('manifest requires a private experiment for '+key)
    if entry is None:
        if entries:
            raise ValueError('manifest lacks the selected case experiment: '+key)
        entry = {'experiment': str(Path(selection).resolve(strict=True))}
    if set(entry) != {'experiment'}:
        raise ValueError('canonical case mapping requires one composed experiment')
    selected = resolve_experiment(Path(selection))
    actual = selected
    if Path(entry['experiment']).resolve() != selected.sources[0].path:
        actual = resolve_experiment(Path(entry['experiment']))
        if _case_protocol(selected.sources[0]) != _case_protocol(actual.sources[0]):
            raise ValueError('operator experiment changes the selected case protocol or resources')
    if case == NETWORK_CASE and (actual.software or not actual.provider.config['netperf']):
        raise ValueError('network validation requires empty software and netperf')
    if case == MONITORING_CASE and actual.provider.config['delete_on_exit']:
        raise ValueError('monitoring requires retained guests')

    if (selected.provider.descriptor.name != actual.provider.descriptor.name
        or _software_roster(selected, case) != _software_roster(actual, case)):
        raise ValueError('operator profiles change the selected software protocol or placement')
    locators = {'base_path', 'ip', 'external_physical_machines', 'placement'}
    if (selected.run.required_prior_phase is None and not selected.run.prepare_for_resume):
        # Fresh matrix children explicitly request teardown through the existing wrapper flag.
        locators.add('delete_on_exit')
    def provider_policy(experiment):
        values = {key: value for key, value in experiment.provider.config.items()
                  if key not in locators | {'tools'}}
        values.setdefault('guest_release', '20.04')
        if not historical:
            # An unspecified public physical attachment is instantiated by the
            # operator environment. Explicit public attachment constraints remain
            # exact. Logical guest links, shaping and netperf never enter this set.
            for name in ('bridge', 'gateway'):
                if name not in selected.provider.config:
                    values.pop(name, None)
                else:
                    values.setdefault(name, 'virbr0' if name == 'bridge' else
                        experiment.provider.config['ip']['prefix']+'.'+
                        str(experiment.provider.config['ip']['middle'])+'.1')
        return values
    if provider_policy(selected) != provider_policy(actual):
        raise ValueError('operator profile changes the selected provider/resource/teardown policy')
    if is_operational_case(selection):
        from input.configuration.resolved_lock import prepare_lock

        prepared = prepare_lock(actual)
        if any(module.descriptor.name == 'kubernetes' for module in actual.software):
            software_phase, = (phase for phase in prepared.plan.phases if phase.phase == 'software')
            if len(software_phase.images) != 9:
                raise ValueError('operational Kubernetes requires all seven stock and two Flannel pins')
        if actual.benchmark is not None:
            from modules.runtime_dispatch import load_benchmark_runtime

            load_benchmark_runtime(prepared, repo_root=_ROOT)
    if (Path(selection).name in ('infra_one_vm.yaml', 'network_netperf_two_vm.yaml')
        and actual.software):
        raise ValueError('operational infrastructure-only cases require an empty software roster')
    if (is_operational_case(selection) and selected.benchmark
        and selected.benchmark.descriptor.name == 'image_classification'):
        pins = actual.benchmark.config.get('image_pins', {})
        identities = {
            'publisher': ('sha256:554ba1575dca03269db21dd9fceaff82ec33a590e4f2e3f6977773bb0cf44312',
                          'sha256:c3cd6df128cb39a3b1e0037b2e4084bfc05bb52b10de9f52e1f0ea07811d4d7f'),
            'subscriber': ('sha256:144b42bc19b0a33b0b4718e901b9ea59bde451f65a9b43d05d1da94cea1e0d62',
                           'sha256:683376a55bf0f91731e17e12f99775b257bf4ec290548395c7339714a25f8359'),
        }
        if (set(pins) != set(identities) or any(
            (expected_source_manifest_digest(pins[role]['source_ref']),
             pins[role]['config_digest']) != identity for role, identity in identities.items())):
            raise ValueError('operational classification requires the accepted immutable A3 pair')
    from modules.pilot_execution import consumed_tools

    if selected.provider.config.get('tools') != actual.provider.config.get('tools'):
        # Only closed consumed locator keys may vary. Fixed content admission proves
        # equal identities; unconsumed locator differences receive no exemption.
        actual_paths = consumed_tools(actual)
        selected_tools = selected.provider.config.get('tools', {})
        actual_tools = actual.provider.config.get('tools', {})
        selected_paths = consumed_tools(selected) if selected_tools else actual_paths
        names = set(selected_tools) | set(actual_tools)
        if (set(selected_paths) != set(actual_paths) or any(
            selected_tools.get(name) != actual_tools.get(name)
            and name not in selected_paths for name in names)):
            raise ValueError('operator profiles change unconsumed tool inputs')
    return {**entry, 'selection_path': str(selected.sources[0].path),
            'selection_sha256': 'sha256:'+selected.sources[0].sha256,
            'experiment_sha256': 'sha256:'+actual.sources[0].sha256,
            'equivalence_policy': ('profiles-and-immutable-workload-image-locators-only-v1'
                                   if historical else 'composed-inputs-and-verified-locators-v2')}


def validate_canonical_admissions(selections, manifest, **assertions):
    """Validate every selected input/output and retained chain before the first child."""
    from input.configuration.resolved_lock import prepare_lock
    from modules.pilot_execution import consumed_tools, output_root, validate_workspace

    retained_chain = None
    for selection in selections:
        mapping = canonical_case_mapping(selection, manifest, for_launch=True)
        experiment = resolve_experiment(Path(mapping['experiment']))
        prepared = prepare_lock(experiment)
        _assert_canonical_options(experiment, **assertions)
        validate_workspace(experiment, fresh=experiment.run.required_prior_phase is None)
        consumed_tools(experiment, prepared)
        output = output_root(experiment)
        chained = (experiment.run.prepare_for_resume
                   or experiment.run.required_prior_phase is not None
                   or experiment.run.targets == ('infrastructure', 'software')
                   and not experiment.provider.config['delete_on_exit'])
        if chained:
            identity = (output, prepared.resume_fingerprint)
            if retained_chain is not None and identity != retained_chain:
                raise ValueError('operational retained legs require one compatible base and admission')
            retained_chain = identity
        else:
            retained_chain = None
