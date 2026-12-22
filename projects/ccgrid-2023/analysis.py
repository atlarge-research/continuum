"""CCGRID offline catalog and paper model, sharing concrete FAST primitives."""

import importlib.util
import argparse
import json
import io
import math
from pathlib import Path

import yaml

from modules.benchmarks.image_classification import runtime

_PATH = Path(__file__).resolve().parents[1] / "fastcontinuum-2023" / "analysis.py"
_SPEC = importlib.util.spec_from_file_location("fastcontinuum_analysis", _PATH)
_FAST = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_FAST)


def catalog():
    """Return all seventeen source workflows, including held local/model cases."""
    return _FAST.read_json(Path(__file__).with_name("cases.json").read_bytes())


def _constraint(demand, capacity, unit):
    """Return finite fixed-model quantities, retaining signed excess as headroom."""
    headroom = capacity - demand
    if not all(math.isfinite(value) for value in (demand, capacity, headroom)):
        raise ValueError("Derived model demand, capacity and headroom must remain finite")
    return {"demand": demand, "capacity": capacity, "headroom": headroom,
            "unit": unit, "passes": demand <= capacity}


def local_constraints(processing_seconds, frequency, endpoint_cores, endpoint_quota):
    """CCGRID Eq1 breakdown; explicit normalized inputs confer no measurement proof."""
    values = [_FAST._number(value, positive=True) for value in  # pylint: disable=protected-access
              (processing_seconds, frequency, endpoint_cores, endpoint_quota)]
    processing, rate, cores, quota = values
    processing_constraint = _constraint(processing * rate, cores * quota, "normalized cores")
    return {"processing": processing_constraint, "viable": processing_constraint["passes"]}


def offload_constraints(processing_seconds, preparation_seconds, frequency, endpoints,
                        worker_cores, worker_quota, endpoint_cores, endpoint_quota,
                        demand_mbps, bandwidth_mbps):
    """CCGRID Eq2 breakdown with independently supplied decimal network demand."""
    # The explicit arguments mirror all independent variables of the paper equation.
    # pylint: disable=too-many-positional-arguments
    values = [_FAST._number(value, positive=True) for value in  # pylint: disable=protected-access
              (processing_seconds, preparation_seconds, frequency, endpoints,
               worker_cores, worker_quota, endpoint_cores, endpoint_quota,
               demand_mbps, bandwidth_mbps)]
    (processing, preparation, rate, count, cores, quota,
     sender, sender_quota, demand, bandwidth) = values
    constraints = {
        "worker_processing": _constraint(processing * rate * count, cores * quota,
                                         "normalized cores"),
        "endpoint_preparation": _constraint(preparation * rate, sender * sender_quota,
                                            "normalized cores"),
        "bandwidth": _constraint(demand, bandwidth, "decimal Mbps"),
    }
    return {**constraints, "viable": all(row["passes"] for row in constraints.values())}


def local_viable(processing_seconds, frequency, endpoint_cores, endpoint_quota):
    """CCGRID Eq1 accepts equality; derived nonfinite quantities reject."""
    return local_constraints(
        processing_seconds, frequency, endpoint_cores, endpoint_quota)["viable"]


def offload_viable(processing_seconds, preparation_seconds, frequency, endpoints,
                   worker_cores, worker_quota, endpoint_cores, endpoint_quota,
                   demand_mbps, bandwidth_mbps):
    """CCGRID Eq2: worker, sender and bandwidth constraints must all hold."""
    # pylint: disable=too-many-positional-arguments
    return offload_constraints(processing_seconds, preparation_seconds, frequency, endpoints,
                               worker_cores, worker_quota, endpoint_cores, endpoint_quota,
                               demand_mbps, bandwidth_mbps)["viable"]


def payload_mbps(mean_payload_bytes, frequency):
    """Application payload demand, including trailer; excludes transport overhead."""
    return (_FAST._number(mean_payload_bytes) * 8 *  # pylint: disable=protected-access
            _FAST._number(frequency, positive=True) / 1e6)  # pylint: disable=protected-access


def analyze(selection, root):
    """Use the same safe loader and completeness policy, with this project's cases."""
    report = _FAST.analyze(selection, root, case_catalog=catalog())
    report['figure8_preparation'] = _prepare_figure8(report, selection, root)
    return report


def _model_settings(directory, result, identity, protocol):
    """Replay shipped configured capacities; this supplies no effective-policy proof."""
    # Exact numeric types exclude booleans from configured interpreter counts.
    # pylint: disable=protected-access,too-many-locals,too-many-boolean-expressions,unidiomatic-typecheck
    path = _FAST._contained(directory, result['artifacts']['experiment.lock']['path'])
    if 'sha256:' + _FAST.digest(path.read_bytes()) != result['lock_sha256']:
        raise ValueError('Figure 8 lock SHA-256 differs')
    experiment, plan = _FAST.load_lock(path)
    canonical = yaml.safe_load(Path(__file__).with_name(identity + '.yaml').read_bytes())
    provider, run = experiment.provider, experiment.run
    if (provider.descriptor.name != 'qemu'
        or any(provider.config.get(key) != value for key, value in {
            'guest_release': '22.04', 'cpu_pin': True, 'delete_on_exit': True,
            'netperf': False}.items())
        or run.targets != ('infrastructure', 'software', 'benchmark')
        or run.prepare_for_resume or run.required_prior_phase is not None
        or experiment.benchmark.id != identity):
        raise ValueError('Figure 8 requires its pinned fresh Jammy QEMU case')
    expected = [(cluster['tier'], spec['cores'], spec['memory_gb'], spec['cpu_quota'])
                for cluster in canonical['infrastructure']['clusters']
                for spec in [cluster['resources']['vms']['spec']]
                for _ in range(cluster['resources']['vms']['count'])]
    actual = [(vm.tier, vm.spec.cores, vm.spec.memory_gb, vm.spec.cpu_quota)
              for vm in experiment.infrastructure.resources]
    network = experiment.infrastructure.network
    wanted = canonical['infrastructure']['network']
    options = {key: value for key, value in experiment.benchmark.config.items()
               if key != 'image_pins'}
    if (actual != expected or options != canonical['benchmark']['config']
        or result['resolved_inputs'] != options
        or network.emulation != wanted['emulation']
        or network.wireless_preset != wanted['wireless_preset']
        or dict(network.overrides) != wanted['overrides'] or network.endpoint_pairs):
        raise ValueError('Figure 8 configured VM, application or network policy differs')
    local = identity.startswith('r02-f08-local')
    if local:
        _, _, declarations, _ = _FAST.local_runtime.planned_scope(experiment, plan)
    else:
        _, _, groups, declarations, _ = runtime._planned_groups(experiment, plan)
        processes = max(1, int(options['application_worker_cpu']))
        if (len(groups) != 1 or type(protocol.get('worker_processes')) is not int
            or protocol['worker_processes'] != processes):
            raise ValueError('Figure 8 configured interpreter count differs')
    if (len(result['observed_images']) != sum(len(image.target_vm_ids)
                                             for image in declarations.values())
        or {image['role'] for image in result['observed_images']} != set(declarations)):
        raise ValueError('Figure 8 native image roles/counts differ')
    for role, declared in declarations.items():
        images = [image for image in result['observed_images'] if image['role'] == role]
        if (len(images) != len(declared.target_vm_ids)
            or {image['vm_id'] for image in images} != set(declared.target_vm_ids)):
            raise ValueError('Figure 8 native image participants differ')
        for image in images:
            if (image['source_ref'] != declared.source_ref
                or image['manifest_digest'] != declared.source_digest
                or image['config_digest'] != declared.expected_config_digest):
                raise ValueError('Figure 8 native image declaration differs')
    return {'frequency_hz': options['frequency'],
            'endpoint_cores': 1, 'endpoint_quota': actual[-1][3],
            'worker_cores': None if local else actual[1][1],
            'worker_quota': None if local else actual[1][3],
            'publishers': 1 if local else len(actual) - 2,
            'worker_processes': 1 if local else processes,
            'bandwidth_mbps': None if local or not network.emulation else
            wanted['overrides']['edge_endpoint_throughput']}


def _workload_data(identity):
    """Project admitted producer fingerprints across families, preserving their provenance."""
    return _FAST.workload_data(identity)


def _prepare_figure8(report, selection, root):
    """Prepare coefficients and A/B coordinates only from admitted native case records."""
    # pylint: disable=protected-access,too-many-locals
    prepared = {'status': 'incomplete', 'reasons': [], 'observations': {},
                'coefficients': {}, 'model_coordinates': {},
                'qualification': 'held: configured policy only; effective resources, links and '
                                 'whole-case backend qualification remain open'}
    records = {row['case']: row for row in report['cases'] if row['figure'] == 8}
    required = {'r02-f08-local': {'local_processing_ms', 'local_latency_ms'},
                'r02-f08-local-normalize': {'local_processing_ms'},
                'r02-f08-offload': {'service_ms', 'preparation_ms', 'rtt_ms'},
                'r02-f08-offload-normalize': {'service_ms', 'preparation_ms', 'payload_bytes'}}
    policies = {}
    for identity, metrics in required.items():
        record = records[identity]
        try:
            if (not record.get('observations_complete')
                or not metrics <= record['metrics'].keys()):
                raise ValueError('Required native metrics incomplete')
            chosen = selection['cases'][identity]
            settings = []
            for run in chosen['runs']:
                directory = _FAST._contained(root, run['directory'])
                raw = (directory / 'result.json').read_bytes()
                if _FAST.digest(raw) != run['result_sha256']:
                    raise ValueError('Selected result SHA-256 differs')
                result = _FAST.read_json(raw)
                if result['run_id'] != run['run_id']:
                    raise ValueError('Selected run identity differs')
                settings.append(_model_settings(directory, result, identity, chosen['protocol']))
            if not settings or any(value != settings[0] for value in settings):
                raise ValueError('Figure 8 configured repetition policies differ')
            policies[identity] = settings[0]
        except (ValueError, KeyError, TypeError, OSError) as exc:
            prepared['reasons'].append(identity + ': ' + str(exc))
    if prepared['reasons']:
        return prepared
    try:
        identities = [_workload_data(row['input_identity']) for row in records.values()]
        if any(value != identities[0] for value in identities):
            raise ValueError('Figure 8 cross-family photo/model fingerprints differ')
    except (ValueError, KeyError, TypeError) as exc:
        prepared['reasons'].append(str(exc))
        return prepared
    prepared['sources'] = {identity: {key: row[key] for key in
        ('selected_runs', 'protocol_sha256', 'input_identities', 'limitations')}
        for identity, row in records.items()}
    def mean(identity, metric):
        return records['r02-f08-' + identity]['metrics'][metric]['mean']
    local = mean('local-normalize', 'local_processing_ms') / 1000
    service = mean('offload-normalize', 'service_ms') / 1000
    preparation = mean('offload-normalize', 'preparation_ms') / 1000
    payload = mean('offload-normalize', 'payload_bytes')
    prepared['coefficients'] = {'local_processing_seconds': local,
        'offload_worker_service_seconds': service,
        'publisher_preparation_wall_seconds': preparation, 'mean_payload_bytes': payload}
    prepared['observations'] = {label: {'case': identity, 'metrics': records[identity]['metrics']}
                               for label, identity in (('A', 'r02-f08-local'),
                                                       ('B', 'r02-f08-offload'))}
    a, b = policies['r02-f08-local'], policies['r02-f08-offload']
    try:
        prepared['model_coordinates'] = {
            'A': local_constraints(local, a['frequency_hz'], a['endpoint_cores'],
                                   a['endpoint_quota']),
            'B': offload_constraints(service, preparation, b['frequency_hz'], b['publishers'],
                b['worker_cores'], b['worker_quota'], b['endpoint_cores'], b['endpoint_quota'],
                payload_mbps(payload, b['frequency_hz']), b['bandwidth_mbps'])}
    except ValueError as exc:
        prepared['reasons'].append(str(exc))
        return prepared
    prepared.update(status='prepared', configured_policies=policies)
    return prepared


def _figure8_color(capacity, demand):
    """Legacy preference priority; equality is red despite inclusive viability."""
    if demand >= capacity:
        return 'red'
    if demand <= 0.5:
        return 'yellow'
    if demand <= 2:
        return 'blue'
    return 'green'


def render_figure8(report, output_dir):
    """Render prepared configured model points as explicitly held development output."""
    # pylint: disable=protected-access,too-many-locals,import-outside-toplevel,too-many-boolean-expressions
    prepared = report['figure8_preparation']
    expected = {row['case']: row for row in catalog()['cases'] if row['figure'] == 8}
    records = [row for row in report['cases'] if row['figure'] == 8]
    if (prepared['status'] != 'prepared' or prepared['reasons']
        or len(records) != 4 or {row['case'] for row in records} != set(expected)
        or set(prepared['sources']) != set(expected) or not prepared.get('qualification')):
        raise ValueError('Figure 8 requires the exact four prepared source cases')
    run_ids = set()
    for record in records:
        identity = record['case']
        source = prepared['sources'][identity]
        if (record.get('observations_complete') is not True
            or any(not source.get(key) or source[key] != record.get(key) for key in
                   ('selected_runs', 'protocol_sha256', 'input_identities', 'limitations'))):
            raise ValueError('Figure 8 requires complete matching source provenance')
        for run in source['selected_runs']:
            if (not all(run.get(key) for key in
                        ('run_id', 'directory', 'result_sha256', 'evidence'))
                or run['run_id'] in run_ids
                or run['run_id'] not in source['input_identities']
                or run['run_id'] not in source['limitations']):
                raise ValueError('Figure 8 requires distinct provenance-bound runs')
            run_ids.add(run['run_id'])
    by_case = {row['case']: row for row in records}
    def mean(name, metric):
        return _FAST._number(by_case['r02-f08-' + name]['metrics'][metric]['mean'], positive=True)
    coefficients = {
        'local_processing_seconds': mean('local-normalize', 'local_processing_ms') / 1000,
        'offload_worker_service_seconds': mean('offload-normalize', 'service_ms') / 1000,
        'publisher_preparation_wall_seconds': mean('offload-normalize', 'preparation_ms') / 1000,
        'mean_payload_bytes': mean('offload-normalize', 'payload_bytes')}
    if prepared['coefficients'] != coefficients:
        raise ValueError('Figure 8 coefficients differ from normalization measurements')
    policies = prepared['configured_policies']
    a, b = policies['r02-f08-local'], policies['r02-f08-offload']
    coordinates = {
        'A': local_constraints(coefficients['local_processing_seconds'], a['frequency_hz'],
                               a['endpoint_cores'], a['endpoint_quota']),
        'B': offload_constraints(coefficients['offload_worker_service_seconds'],
            coefficients['publisher_preparation_wall_seconds'], b['frequency_hz'], b['publishers'],
            b['worker_cores'], b['worker_quota'], b['endpoint_cores'], b['endpoint_quota'],
            payload_mbps(coefficients['mean_payload_bytes'], b['frequency_hz']),
            b['bandwidth_mbps'])}
    if prepared['model_coordinates'] != coordinates:
        raise ValueError('Figure 8 coordinates differ from normalization-derived constraints')
    points = [{'label': label, 'capacity': coordinates[label][constraint]['capacity'],
               'demand': coordinates[label][constraint]['demand']}
              for label, constraint in (('A', 'processing'), ('B', 'worker_processing'))]
    for point in points:
        point['color'] = _figure8_color(point['capacity'], point['demand'])
    limit = _FAST._number(max(2, *(point[key] for point in points
                                  for key in ('capacity', 'demand'))) * 1.15, positive=True)
    qualification = 'Development model coordinates; scientific qualification remains held.'
    palette = {'red': '#F8CECC', 'yellow': '#FFF2CC', 'blue': '#DAE8FC', 'green': '#D5E8D4'}
    sidecar = {'schema_version': 1, 'figure': 8, 'qualification': qualification,
        'axes': {'x': 'configured capacity (normalized cores)',
                 'y': 'normalization-derived demand (normalized cores)',
                 'limits': [0, limit], 'aspect': 'equal'},
        'color_priority': ['demand >= capacity: red (including equality)',
                           'otherwise demand <= 0.5: yellow',
                           'otherwise demand <= 2: blue', 'otherwise: green'],
        'palette': palette,
        'boundary': 'True y=x with equal axis scales; corrects the legacy unequal-axis drawing. '
                    'Inclusive model viability is unchanged; equality remains viable '
                    'and colors red.',
        'points': points, 'preparation': prepared,
        'source_cases': expected, 'analysis_cases': records,
        'policy': report['policy'], 'catalog_sha256': report['catalog_sha256']}
    serialized = json.dumps(sidecar, indent=2, allow_nan=False) + '\n'
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.patches import Polygon
    figure = Figure(figsize=(6, 6))
    FigureCanvasAgg(figure)
    axis = figure.add_subplot(111)
    regions = {'red': [(0, 0), (0, limit), (limit, limit)],
               'yellow': [(0, 0), (limit, 0), (limit, .5), (.5, .5)],
               'blue': [(.5, .5), (limit, .5), (limit, 2), (2, 2)],
               'green': [(2, 2), (limit, 2), (limit, limit)]}
    for color, vertices in regions.items():
        axis.add_patch(Polygon(vertices, facecolor=palette[color], edgecolor='none'))
    axis.plot([0, limit], [0, limit], color='black', linestyle='--', label='Demand = capacity')
    for point in points:
        axis.scatter(point['capacity'], point['demand'], color='black')
        axis.annotate(point['label'], (point['capacity'], point['demand']),
                      xytext=(6, 6), textcoords='offset points')
    axis.set(xlim=(0, limit), ylim=(0, limit), xlabel=sidecar['axes']['x'],
             ylabel=sidecar['axes']['y'], title='CCGRID Figure 8 — development model coordinates')
    axis.set_aspect('equal', adjustable='box')
    axis.legend()
    figure.text(.5, .02, 'Scientific qualification held. Colors use legacy preference rules.\n'
                'Only local/worker processing is plotted; other constraints are in the sidecar.',
                ha='center', fontsize=8)
    figure.subplots_adjust(bottom=.2, left=.16)
    png = io.BytesIO()
    figure.savefig(png, format='png', dpi=150, metadata={'Description': qualification})
    output_dir = Path(output_dir)
    output_dir.mkdir()
    created = []
    try:
        for name, content in (('figure8.png', png.getvalue()),
                              ('figure8-values.json', serialized.encode('utf-8'))):
            path = output_dir / name
            with path.open('xb') as stream:
                created.append(path)
                stream.write(content)
    except OSError:
        for path in created:
            path.unlink()
        output_dir.rmdir()
        raise


def main(argv=None):
    """Write the analysis report and optionally render one selected figure."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('selection', type=Path)
    parser.add_argument('output', type=Path)
    renders = parser.add_mutually_exclusive_group()
    renders.add_argument('--figure6-dir', type=Path,
                         help='fresh directory for the four deployment latency breakdowns')
    renders.add_argument('--figure8-dir', type=Path,
                        help='fresh directory for development Figure 8 PNG and provenance JSON')
    renders.add_argument('--endpoint-scaling-dir', type=Path,
                        help='fresh directory for development endpoint scaling PDF and provenance')
    args = parser.parse_args(argv)
    report = analyze(_FAST.read_json(args.selection.read_bytes()), args.selection.parent)
    if args.figure6_dir is not None:
        _FAST.check_render_paths(args.output, (args.figure6_dir,))
        _FAST.render_breakdown(report, args.figure6_dir, case_catalog=catalog())
    if args.endpoint_scaling_dir is not None:
        _FAST.check_render_paths(args.output, (args.endpoint_scaling_dir, args.figure8_dir))
        _FAST.render_endpoint_scaling(report, args.endpoint_scaling_dir, case_catalog=catalog())
    if args.figure8_dir is not None:
        report_path, figure_path = args.output.resolve(), args.figure8_dir.resolve()
        if (report_path == figure_path or figure_path in report_path.parents
            or report_path in figure_path.parents):
            raise ValueError('The report path conflicts with Figure 8 outputs')
        if args.output.exists():
            raise FileExistsError(args.output)
        render_figure8(report, args.figure8_dir)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
    return 0 if all(case['status'] == 'complete' for case in report['cases']) else 2


if __name__ == "__main__":
    raise SystemExit(main())
