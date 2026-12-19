"""Acquire one complete NodeMetrics response for the requested workers."""

import math
import time

from input.configuration.runtime_receipt import decode_json


def _remaining(deadline, clock):
    remaining = deadline - clock()
    if not math.isfinite(remaining) or remaining <= 0:
        raise ValueError('Node metrics acquisition deadline exceeded')
    return remaining


def read_worker_metrics(kube, workers, deadline, *, retry_missing, poll_seconds=1, pause=None,
                        clock=None):
    """Require one complete worker set within the caller's acquisition deadline."""
    if (not isinstance(workers, (tuple, list)) or not workers
            or not all(isinstance(name, str) and name for name in workers)
            or len(set(workers)) != len(workers)):
        raise ValueError('Expected distinct worker names')
    if clock is None:
        clock = time.monotonic
    while True:
        response = decode_json(kube('get', '--raw', '/apis/metrics.k8s.io/v1beta1/nodes',
                                    timeout=_remaining(deadline, clock)))
        if not isinstance(response, dict) or not isinstance(response.get('items'), list):
            raise ValueError('Invalid Node metrics list')
        samples = {}
        for row in response['items']:
            metadata = row.get('metadata') if isinstance(row, dict) else None
            name = metadata.get('name') if isinstance(metadata, dict) else None
            if not isinstance(name, str) or not name or name in samples:
                raise ValueError('Invalid or duplicate Node metrics name')
            samples[name] = row
        remaining = _remaining(deadline, clock)
        if all(name in samples for name in workers):
            return {name: samples[name] for name in workers}
        if not retry_missing:
            raise ValueError('Current worker metrics missing')
        (pause or time.sleep)(min(poll_seconds, remaining))
