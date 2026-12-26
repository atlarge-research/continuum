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
from input.configuration.image_requirements import (
    expected_source_manifest_digest, local_oci_archive_path,
)
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration.yaml_io import load_yaml_source
from scripts.test.support import result_files
from scripts.test.support.scenarios import MONITORING_CASE, NETWORK_CASE, OPERATIONAL_CASES


_ROOT = Path(__file__).resolve().parents[3]


def is_operational_case(path):
    """Identify the six maintained public operational selections, not private copies."""
    return Path(path).resolve() in {
        _ROOT / name for cases in OPERATIONAL_CASES.values() for name in cases
    }


def prepare_canonical_case(prepared, run_id, *, output_dir=None, base_path=None,
                           middle_ip=None, middle_ip_base=None,
                           external_physical_machines=None, delete_on_exit=False):
    """Prepare a child handoff using the exact composition checked at selection."""
    # pylint: disable=import-outside-toplevel
    from modules.pilot_execution import prepare_invocation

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
    context = {'prepared': prepared, 'evidence_root': admission.evidence_root, 'run_id': run_id,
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
    """Return only the fields persisted in the child summary."""
    return read_canonical_outcome(stdout, stderr, exit_code, context)[:3]


def read_canonical_outcome(stdout, stderr, exit_code, context):
    """Check this child's outcome and return its verified receipt for offline use."""
    # Only the admitted path needs the coordinator and portable receipt readers.
    # pylint: disable=import-outside-toplevel
    from infrastructure import ansible
    from input.configuration.runtime_receipt import canonical_json, decode_json
    from modules.benchmarks.result_bundle import load_result_bundle
    from modules.pilot_execution import read_fresh_phase_result, read_retained_phase_result
    from modules.infrastructure.qemu.phase_attempt import _private_bytes

    prepared = context['prepared']
    benchmark = prepared.experiment.benchmark
    basename = 'result.json' if 'benchmark' in prepared.plan.targets else 'phase_leg.json'
    if (prepared.experiment.run.prepare_for_resume
        or prepared.experiment.run.targets == ('software',)):
        basename = 'retained_leg.json'
    expected = context['evidence_root']/context['run_id']/basename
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
            return False, f'Exit code {exit_code} (expected 0)', binding, None
        for name, stream in (("stdout", stdout), ("stderr", stderr)):
            if ansible.has_failed_hosts(stream.splitlines()) or "non-zero return code" in stream:
                return False, f"Ansible reported FAILED or UNREACHABLE in {name}", binding, None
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
            if benchmark.descriptor.name == 'image_classification':
                _check_classification_images(prepared, receipt['observed_images'])
            criteria = context.get('success_detection', {})
            if 'canonical_classification_latency_max_ms' in criteria:
                _canonical_classification_metrics(expected.parent, prepared, receipt,
                    criteria['canonical_classification_latency_max_ms'])
        # Phase writers require canonical bytes. Portable bundles also allow
        # alternate JSON formatting, with the same strict keys and value types.
        verified = canonical_json(receipt)
        if raw != verified + b'\n' and (
            basename != 'result.json'
            or canonical_json(decode_json(raw.decode('utf-8'))) != verified
        ):
            raise ValueError('canonical receipt changed during validation')
        reason = 'Success: canonical invocation receipt and exact lock verified'
        return True, reason, binding, receipt
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        if exit_code != 0:
            binding['evidence_error'] = str(error)
            return False, f'Exit code {exit_code} (expected 0)', binding, None
        return False, 'Canonical evidence failed: '+str(error), binding, None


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


def _check_classification_images(prepared, observed):
    """Match each image observation to its locked guest and registry reference."""
    # pylint: disable=import-outside-toplevel
    from infrastructure.pinned_image_registry import SharedRegistry
    from input.configuration.image_requirements import verified_image_ref

    options = prepared.experiment.provider.config
    authority = f"127.0.0.1:{options.get('registry_port', 5000)}"
    namespace = options.get('registry_namespace')
    phases = prepared.plan.phases
    registry = None
    if namespace is not None:
        software = tuple(image for phase in phases if phase.phase == 'software'
                         for image in phase.images)
        registry = SharedRegistry(authority, namespace, software)
    benchmark, = (phase for phase in phases if phase.phase == 'benchmark')
    expected = {(image.role, vm): image for image in benchmark.images for vm in image.target_vm_ids}
    if {(row['role'], row['vm_id']) for row in observed} != expected.keys():
        raise ValueError('classification image targets differ from the lock')
    for row in observed:
        image = expected[row['role'], row['vm_id']]
        if (row['source_ref'] != image.source_ref
            or row['manifest_digest'] != image.source_manifest_digest
            or row['config_digest'] != image.expected_config_digest):
            raise ValueError('classification image pins differ from the lock')
        verified_image_ref(
            (image,), {image.local_name: row['staged_ref']}, authority, image.owner, image.role,
            mapped_repository=registry.destination(image) if registry else None,
        )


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
        _, prepared = resolve_canonical_case(path, manifest)
        experiment = prepared.experiment
    else:
        experiment = resolve_experiment(Path(path))
    return experiment.provider.descriptor.name == provider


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


def save_test_results(results: List[Dict], output_dir: str) -> str:
    """Write stdout and stderr once each. Publish the summary after all case files."""
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S", time.gmtime())
    report = result_files.output_directory(output_dir) / f"test_results_{stamp}.json"
    directory = report.with_suffix("")
    directory.mkdir(parents=True)
    records = []
    for index, result in enumerate(results, 1):
        row = dict(result, failure_class=classify_test_failure(result))
        folder = directory / result_files.folder(index, row.get("config_path", ""))
        folder.mkdir()
        for name in result_files.STREAMS:
            raw = row.pop(name, "").encode("utf-8", errors="surrogateescape")
            path = folder / (name + ".txt")
            with path.open("xb") as stream:
                stream.write(raw)
            row[name + "_artifact"] = str(path.relative_to(report.parent))
            row[name + "_sha256"] = result_files.digest(raw)
        metadata = folder / "metadata.json"
        with metadata.open("x", encoding="utf-8") as stream:
            json.dump(row, stream, indent=2, allow_nan=False)
            stream.write("\n")
        row["metadata_artifact"] = str(metadata.relative_to(report.parent))
        records.append(row)

    passed = sum(1 for row in records if row.get("success"))
    summary = {
        "schema_version": result_files.SCHEMA_VERSION,
        "timestamp": stamp,
        "total_tests": len(records),
        "passed": passed,
        "failed": len(records) - passed,
        "artifacts_dir": directory.name,
        "results": records,
    }
    with report.open("x", encoding="utf-8") as stream:
        json.dump(summary, stream, indent=2, allow_nan=False)
        stream.write("\n")
    return str(report)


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


def _software_roster(experiment, fixed_pins):
    varying = () if fixed_pins else ('image_pins', 'flannel_manifest_sha256')
    return [(item.id, item.descriptor.name, item.assigned_vm_ids,
             {key: value for key, value in item.config.items() if key not in varying})
            for item in experiment.software]


def _classification_pair(benchmark):
    return {
        role: (expected_source_manifest_digest(pin['source_ref']), pin['config_digest'])
        for role, pin in benchmark.config.get('image_pins', {}).items()
    }


def _check_classification_pair(selected, actual, historical):
    if historical:
        # The canonical-v2 selection omitted pins and required the A3 exports.
        expected = {
            'publisher': (
                'sha256:554ba1575dca03269db21dd9fceaff82ec33a590e4f2e3f6977773bb0cf44312',
                'sha256:c3cd6df128cb39a3b1e0037b2e4084bfc05bb52b10de9f52e1f0ea07811d4d7f',
            ),
            'subscriber': (
                'sha256:144b42bc19b0a33b0b4718e901b9ea59bde451f65a9b43d05d1da94cea1e0d62',
                'sha256:683376a55bf0f91731e17e12f99775b257bf4ec290548395c7339714a25f8359',
            ),
        }
    else:
        expected = _classification_pair(selected)
    if set(expected) != {'publisher', 'subscriber'} or _classification_pair(actual) != expected:
        raise ValueError('operational classification requires the selected MQTT image pair')
    if not historical:
        for pin in actual.config['image_pins'].values():
            path = local_oci_archive_path(pin['source_ref'])
            if path is None or path.startswith('/REPLACE_WITH_PRIVATE_INPUT/'):
                raise ValueError('operational classification requires private OCI archives')


def resolve_canonical_case(selection, manifest, *, historical=False, for_launch=False,
                           preflight_tools=False):
    """Return the public/private binding and the lock of that same validated experiment."""
    if historical and for_launch:
        raise ValueError('cannot launch with historical runner policy')

    entries = manifest.get('experiments', {}) if manifest else {}
    key = Path(selection).as_posix()
    entry = entries.get(key)
    # Public selections describe the protocol. Launch only the operator's separate copy.
    operational = is_operational_case(selection)
    # Apply the same case rules to launch and replay. Preserve the v2 read policy.
    case = None if historical else Path(selection).resolve()
    if for_launch and (operational or case in (NETWORK_CASE, MONITORING_CASE)):
        if entry is None or Path(entry['experiment']).resolve() == case:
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

    fixed_pins = case == MONITORING_CASE or (operational and case is not None)
    if (selected.provider.descriptor.name != actual.provider.descriptor.name
        or _software_roster(selected, fixed_pins) != _software_roster(actual, fixed_pins)):
        raise ValueError('operator profiles change the selected software protocol or placement')
    locators = {'base_path', 'ip', 'external_physical_machines', 'placement'}
    if (selected.run.required_prior_phase is None and not selected.run.prepare_for_resume):
        # Fresh matrix children explicitly request teardown through the existing wrapper flag.
        locators.add('delete_on_exit')
    prepared = prepare_lock(actual)
    if operational:
        if any(module.descriptor.name == 'kubernetes' for module in actual.software):
            software_phase, = (phase for phase in prepared.plan.phases if phase.phase == 'software')
            if len(software_phase.images) != 9:
                raise ValueError('operational Kubernetes requires all seven stock and two Flannel pins')
        # An isolated loopback port is a host attachment. Keep the chosen value
        # in the executed lock and require it across every retained phase.
        if (not historical and prepared.plan.image_declarations
            and 'registry_port' not in selected.provider.config
            and 'registry_namespace' not in selected.provider.config
            and 'registry_namespace' not in actual.provider.config):
            locators.add('registry_port')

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
    if operational and actual.benchmark is not None:
        from modules.runtime_dispatch import load_benchmark_runtime

        load_benchmark_runtime(prepared, repo_root=_ROOT)
    if (Path(selection).name in ('infra_one_vm.yaml', 'network_netperf_two_vm.yaml')
        and actual.software):
        raise ValueError('operational infrastructure-only cases require an empty software roster')
    if (operational and selected.benchmark
        and selected.benchmark.descriptor.name == 'image_classification'):
        _check_classification_pair(selected.benchmark, actual.benchmark, historical)
    from modules.pilot_execution import consumed_tools

    if selected.provider.config.get('tools') != actual.provider.config.get('tools'):
        # Only closed consumed locator keys may vary. Fixed content admission proves
        # equal identities; unconsumed locator differences receive no exemption.
        actual_paths = consumed_tools(actual, prepared)
        selected_tools = selected.provider.config.get('tools', {})
        actual_tools = actual.provider.config.get('tools', {})
        selected_paths = consumed_tools(selected) if selected_tools else actual_paths
        names = set(selected_tools) | set(actual_tools)
        if (set(selected_paths) != set(actual_paths) or any(
            selected_tools.get(name) != actual_tools.get(name)
            and name not in selected_paths for name in names)):
            raise ValueError('operator profiles change unconsumed tool inputs')
    elif preflight_tools:
        consumed_tools(actual, prepared)
    binding = {
        **entry,
        'selection_path': str(selected.sources[0].path),
        'selection_sha256': 'sha256:'+selected.sources[0].sha256,
        'experiment_sha256': 'sha256:'+actual.sources[0].sha256,
        'equivalence_policy': ('profiles-and-immutable-workload-image-locators-only-v1'
                               if historical else 'composed-inputs-and-verified-locators-v2'),
    }
    return binding, prepared


def validate_canonical_admissions(selections, manifest, **assertions):
    """Validate every selected input/output and retained chain before the first child."""
    from modules.pilot_execution import output_root, validate_workspace

    retained_chain = None
    for selection in selections:
        _, prepared = resolve_canonical_case(
            selection, manifest, for_launch=True, preflight_tools=True,
        )
        experiment = prepared.experiment
        _assert_canonical_options(experiment, **assertions)
        validate_workspace(experiment, fresh=experiment.run.required_prior_phase is None)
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
