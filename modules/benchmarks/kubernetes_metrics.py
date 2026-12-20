"""Read Kubernetes worker metrics and decode resource quantities exactly."""

from fractions import Fraction
import math
import re
import time

from input.configuration.runtime_receipt import decode_json


_QUANTITY = re.compile(
    r"([+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,2})?)"
    r"(Ki|Mi|Gi|Ti|Pi|Ei|n|u|m|k|K|M|G|T|P|E)?"
)
_SCALES = {"": Fraction(1), "n": Fraction(1, 10**9), "u": Fraction(1, 10**6),
           "m": Fraction(1, 1000), "k": Fraction(1000), "K": Fraction(1000)}
_SCALES.update({suffix: Fraction(1000**power)
                for power, suffix in enumerate(("M", "G", "T", "P", "E"), 2)})
_SCALES.update({suffix: Fraction(1024**power)
                for power, suffix in enumerate(("Ki", "Mi", "Gi", "Ti", "Pi", "Ei"), 1)})


def positive_quantity(value):
    """Read an exact positive core or byte quantity within the supported int64 limit."""
    if not isinstance(value, str) or len(value) > 128:
        raise ValueError("resources: expected a bounded Kubernetes quantity string")
    match = _QUANTITY.fullmatch(value)
    if match is None:
        raise ValueError("resources: unsupported Kubernetes quantity representation")
    number = Fraction(match[1]) * _SCALES[match[2] or ""]
    if not 0 < number <= 2**63 - 1:
        raise ValueError("resources: quantity outside the supported positive int64 range")
    return number


def metric_quantity(value):
    """Also accept zero measurements with native metric units."""
    if isinstance(value, str) and len(value) <= 128 and re.fullmatch(
            r'0+(?:\.0+)?(?:n|u|m|Ki|Mi|Gi|Ti|K|M|G|T)?', value):
        return Fraction(0)
    return positive_quantity(value)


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
