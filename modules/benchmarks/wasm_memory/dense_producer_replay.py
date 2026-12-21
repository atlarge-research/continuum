"""Reproduce dense private R12 Metrics values from the exact decoder inputs."""

# pylint: disable=protected-access
from modules.benchmarks import analysis
from modules.benchmarks.wasm_memory import (
    dense_memory_replay, memory_operands, metrics_producer, producer_replay,
)


def _prefixes(inputs, run, phases, capture, *, reference, option):
    """Verify the two native windows enclose the same growing worker ledger."""
    require = analysis.require
    limit = (metrics_producer.DENSE_400_PREFIX_LIMIT if run.dense_400
             else metrics_producer.DENSE_PREFIX_LIMIT)
    require(capture['kind'] == 'R12DenseMetricsProducerSelectionV1'
            and capture['prefix_limit'] == limit
            and capture['capture_status'] == 'captured' and capture['errors'] == []
            and all(capture[key] is False for key in ('http_attribution_qualified',
                     'producer_clock_qualified', 'scientific_qualified'))
            and set(capture['snapshots']) == {'before', 'after'},
            'R12 dense private producer capture is held')
    before, after = producer_replay._snapshots(
        inputs, run, capture['snapshots'], limit=limit, reference=reference, option=option)
    metrics_producer.verify_prefix_growth(before, after)
    idle, loaded = phases['baseline'], phases['loaded']
    require(before.evidence['owner_boot_id'] == idle['owner'] == loaded['owner']
            == after.evidence['owner_boot_id']
            and before.evidence['owner_raw_ns'][1] <= idle['bounds'][0]
            < loaded['bounds'][1] <= after.evidence['owner_raw_ns'][0]
            and before.evidence['raw_ns'][1] <= after.evidence['raw_ns'][0],
            'R12 dense producer clocks do not bracket both phases')
    return before, after


def producer_inputs(directory, *, include_operands=False):
    """Return checked inputs and final Nodes only for a complete producer replay."""
    # Keep the raw custody and scientific limitations explicit in this diagnostic.
    report = {'kind': 'R12DenseProducerReplayV1', 'status': 'held', 'holds': [], 'phases': {},
              'continuous_coverage': False, 'http_request_identity_qualified': False,
              'scientific_qualified': False}
    try:
        inputs, run, nodes, dense = dense_memory_replay._authenticate(
            directory, allow_private_400=True)
        ledger, phases, _, created, _, _ = dense
        report.update(run_id=inputs.result['run_id'], native_bound_pods=len(created))
        analysis.require(not any(p['provisional'].get('metrics_quarantine')
                                 for p in phases.values()),
                         'R12 private capture contains quarantined Metrics samples')
        reference, option = producer_replay._scope(inputs, run)
        capture = inputs.document(metrics_producer.DENSE_ROLE, metrics_producer.DENSE_RESERVE)
        report['capture'] = {'status': capture['capture_status'], 'errors': capture['errors']}
        before, after = _prefixes(inputs, run, phases, capture, reference=reference, option=option)
        endpoint = producer_replay._endpoint(inputs, ledger, run)
        scrapes, selected, ledger_report = producer_replay._decode_ledger(
            after, endpoint, count=run.count)
        report.update(producer=after.identity, endpoint=endpoint, ledger=ledger_report,
                      snapshots={'before': before.evidence, 'after': after.evidence})
        worker = {'vm_id': run.worker.vm_id, 'runtime_node': run.worker.name.replace('_', '')}
        for name, phase in phases.items():
            exact = producer_replay._phase(inputs.read, inputs.result, worker, name,
                data=phase['data'], clock_report=phase['provisional'], inputs=scrapes,
                selected=selected, created=created)
            report['phases'][name] = exact
            exact['sample_stop_reason'] = phase['sample_stop_reason']
            if phase['sample_stop_reason'] is not None:
                report['holds'].append(f'R12 dense {name} sampling stopped at its reserve')
            if min(exact['distinct_joint_points'].values()) < 2:
                report['holds'].append(f'R12 dense {name} lacks repeated jointly enclosed points')
        if ledger_report['selection_limit'] or ledger_report['scrape_gaps']:
            report['holds'].append('R12 dense producer ledger retains capture gaps')
        if ledger_report.get('file_limit'):
            report['holds'].append('R12 dense producer capture reached its file limit')
        if not report['holds']:
            if include_operands:
                report['operands'] = memory_operands._rows(inputs.result,
                    {name: phase['data'] for name, phase in phases.items()},
                    report['phases'], run.uid)
            report['status'] = 'discrete_windows_matched'
            return inputs, nodes, report
    except producer_replay._FAILURES as error:
        report['holds'].append((str(error) or type(error).__name__)[:512])
    return None, None, report


def replay(directory, *, include_operands=False):
    """Reproduce the exact private values, retaining scoped holds and discrete windows."""
    return producer_inputs(directory, include_operands=include_operands)[2]
