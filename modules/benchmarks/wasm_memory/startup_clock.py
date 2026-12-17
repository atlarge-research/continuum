"""Capture the worker wall clock against owner RAW time for R12 Figures 8 and 9."""

import re
import time

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import analysis
from modules.benchmarks.analysis import integer, require
from modules.benchmarks.empty import clock

ROLE = 'startup-clock.json'
DENSITIES = (10, 400)


class Capture:
    """Keep clock failures separate from functional results and always stop the observer."""

    def __init__(self):
        self.errors = []
        self.end_ns = None
        self.observer = None

    def _record(self, _role, raw):
        self.observer = analysis.decode(raw)

    def _finish(self, window, primary=None):
        try:
            window.finish()
        except BaseException as error:
            if not isinstance(error, Exception):
                if primary is None:
                    raise
                primary.add_note('R12 clock stop interrupted: '+type(error).__name__)
            self.errors.append('stop: '+str(error)[:240])

    def execute(self, run, nodes):
        """Arm and sample before create, then bracket the last observed application."""
        window, primary = None, None
        try:
            try:
                worker, = (node for node in nodes if node['metadata']['uid']
                           == run.nodes[run.worker.vm_id]['node_uid'])
                window = clock.Window(run.deployment, [(run.worker, worker)], run.directory.name,
                    self._record, resource=True, initial_sampling=(.05, 120), sample_interval=.25)
                window.start()
            except Exception as error:  # pylint: disable=broad-exception-caught
                self.errors.append('start: '+str(error)[:240])
                if window is not None:
                    retiring, window = window, None
                    self._finish(retiring)
            run.execute()
        except BaseException as error:
            primary = error
            raise
        finally:
            if window is not None:
                try:
                    self.end_ns = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
                except BaseException as error:
                    if not isinstance(error, Exception):
                        if primary is None:
                            primary = error
                            raise
                        primary.add_note('R12 clock read interrupted: '+type(error).__name__)
                    self.errors.append('owner: '+str(error)[:240])
                finally:
                    self._finish(window, primary)

    def save(self, run, stream_limit):
        """Charge optional bytes only after both execution and guarded workload cleanup."""
        status = {'errors': self.errors, 'observation_end_ns': self.end_ns}
        raw = canonical_json({**status, 'observer': self.observer})
        if len(raw) > min(stream_limit, run.native_byte_limit-run.native_bytes):
            self.errors.append('clock receipt exceeds remaining native budget')
            raw = canonical_json({**status, 'observer': None})
        run.save(ROLE, raw)


def _worker_clock(run, capture):
    require(capture['errors'] == [], 'startup clock capture failed')
    worker = run.worker
    data = capture['observer']
    observer = analysis.validate_causal_clock(data, run.directory.name, 'node-'+str(worker.vm_id),
                                               resource=True)
    identity = run.nodes[worker.vm_id]
    argv = clock.observer_argv(run.deployment, worker, resource=True)
    require(observer['node_uid'] == identity['node_uid']
            and observer['boot_id'] == identity['boot_id']
            and observer['stderr_encoding'] == 'base64' and observer['argv'] == argv,
            'startup worker identity or observer command differs')
    return observer


def _hello_interval(raw, observer):
    """Treat undisplayed fractional digits as uncertainty, including absent fractions."""
    first = raw.split(b'\n', 1)[0]
    stamp, separator, message = first.partition(b' ')
    require(separator and message == b'stdout F Hello, World!', 'startup marker differs')
    text = stamp.decode('ascii')
    earliest = analysis.timestamp(text)
    fraction = re.search(r'\.(\d+)', text)
    resolution = 10**(9-len(fraction[1])) if fraction else 10**9
    latest = earliest+resolution-1
    return (analysis.causal_event(earliest, observer)['lower_ns'],
            analysis.causal_event(latest, observer)['upper_ns'])


def bounds(run, capture, submission, starts):
    """Bound submission to the last initial Hello frame from verified startup operands."""
    require(not run.memory and run.count in DENSITIES and len(starts) == run.count
            and set(starts) == set(run.cri) == set(run.pod_uids.values()),
            'startup clock population differs')
    observer = _worker_clock(run, capture)
    before, after = integer(submission['owner_before_ns']), integer(submission['owner_after_ns'])
    end = integer(capture['observation_end_ns'])
    require(submission['job_uid'] == run.uid
            and submission['clock'] == 'CLOCK_MONOTONIC_RAW'
            and submission['owner_boot_id'] == observer['reference']['boot_id']
            and observer['samples'][0]['after_ns'] <= before < after < end
            <= observer['samples'][-1]['before_ns'], 'startup owner clock fences differ')
    intervals = [_hello_interval(raw, observer) for raw in starts.values()]
    require(all(after < lower <= upper < end for lower, upper in intervals),
            'startup Hello and submission order uncertain')
    return {'lower_ns': max(lower for lower, _ in intervals)-after,
            'upper_ns': max(upper for _, upper in intervals)-before}
