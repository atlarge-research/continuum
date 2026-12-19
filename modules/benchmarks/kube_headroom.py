"""Admission headroom for cached sleep Jobs on stock Flannel workers."""

from dataclasses import dataclass
from decimal import Decimal
import ipaddress
import re

from modules.benchmarks.analysis import require


@dataclass(frozen=True)
class WorkerSize:
    """Bind the selected Pod count to the controller and worker VM resources."""

    pods: int
    cores: int
    memory_gib: int

    @property
    def request_bytes(self):
        """Reserve 500 MiB per application even for the BestEffort memory observation."""
        return self.pods*500*1024**2


FULL = WorkerSize(100, 8, 64)
HALF = WorkerSize(50, 6, 32)
SMALL = WorkerSize(25, 4, 16)


def worker_size(pods):
    """Size the worker from its share of the requested Pods."""
    for size in (FULL, HALF, SMALL):
        if isinstance(pods, int) and pods == size.pods:
            return size
    raise ValueError('Unsupported sleep Pod count per worker')


def quantity(value, resource):
    """Use exact base units for observed CPU and memory requests."""
    value = str(value)
    pattern = (r'([0-9]+(?:\.[0-9]+)?)(m?)' if resource == 'cpu'
               else r'([0-9]+)(Ki|Mi|Gi|Ti|k|M|G|T)?')
    match = re.fullmatch(pattern, value)
    require(match is not None, 'Unsupported current Kubernetes quantity')
    scales = {'': 1, None: 1, 'm': Decimal('.001'), 'Ki': 1024,
              'Mi': 1024**2, 'Gi': 1024**3, 'Ti': 1024**4,
              'k': 1000, 'M': 1000**2, 'G': 1000**3, 'T': 1000**4}
    return Decimal(match[1])*scales[match[2]]


def for_worker(node, assigned, size):
    """Charge running demand, init peaks, overhead and even terminal IP allocations."""
    pods = [row for row in assigned
            if row.get('status', {}).get('phase') not in ('Succeeded', 'Failed')]
    require(node['spec'].get('podCIDR') and any(
        row['metadata'].get('labels', {}).get('app') == 'flannel'
        and row['status'].get('phase') == 'Running'
        and any(condition['type'] == 'Ready' and condition['status'] == 'True'
                for condition in row['status'].get('conditions', [])) for row in pods),
        'Worker PodCIDR or current Ready CNI is missing')
    pool = ipaddress.IPv4Network(node['spec']['podCIDR'], strict=True)
    require(node['spec'].get('podCIDRs', [str(pool)]) == [str(pool)],
            'Worker requires one consistent IPv4 PodCIDR')
    consumers = [row for row in assigned if not row['spec'].get('hostNetwork', False)]
    for pod in consumers:
        addresses = pod.get('status', {}).get('podIPs', [])
        if not addresses and pod.get('status', {}).get('podIP'):
            addresses = [{'ip': pod['status']['podIP']}]
        require(len(addresses) <= 1 and all(
            ipaddress.IPv4Address(row['ip']) in pool for row in addresses),
            'Current worker Pod IP is outside its selected IPv4 pool')
    # Flannel host-local reserves network, broadcast and the first usable
    # address for its bridge gateway. Keep even terminal Pod allocations charged.
    cni_free = pool.num_addresses-3-len(consumers)
    require(cni_free >= size.pods, f'Worker IPv4 PodCIDR has fewer than {size.pods} free addresses')
    allocated = node['status']['allocatable']
    require(int(allocated['pods'])-len(pods) >= size.pods,
            f'Worker has fewer than {size.pods} free Pod slots')
    # The cache and measured Jobs run separately. The cache asks for half the worker CPUs.
    cpu = max(Decimal(size.cores)/2, Decimal(size.pods*50)/1000)
    totals = {'cpu': cpu, 'memory': Decimal(size.request_bytes)}
    for pod in pods:
        spec = pod['spec']
        for resource in totals:
            regular = sum(quantity(container.get('resources', {}).get('requests', {}).get(
                resource, '0'), resource) for container in spec['containers'])
            initial = max([quantity(container.get('resources', {}).get('requests', {}).get(
                resource, '0'), resource) for container in spec.get('initContainers', [])]
                          or [Decimal(0)])
            totals[resource] += max(regular, initial)+quantity(
                spec.get('overhead', {}).get(resource, '0'), resource)
    require(all(quantity(allocated[key], key) >= value
                for key, value in totals.items()),
            'Worker allocatable resources cannot admit the selected Job')
    return {'node': node, 'pods': pods, 'cni_allocations_charged': len(consumers),
            'cni_free_addresses': cni_free,
            'required_requests': {key: str(value) for key, value in totals.items()}}
