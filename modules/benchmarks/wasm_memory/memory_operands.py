"""Read the Linux memory fields used for R12 estimates."""

import re

from modules.benchmarks import analysis

_COLUMNS = ('total', 'used', 'free', 'shared', 'buff/cache', 'available')


def free_bytes(raw):
    """Read the six decimal fields from the unique Mem row of free --bytes."""
    memory, = (line.split()[1:] for line in raw.splitlines() if line.startswith('Mem:'))
    analysis.require(len(memory) == len(_COLUMNS) and all(value.isdecimal() for value in memory),
                     'R12 invalid free byte output')
    return dict(zip(_COLUMNS, map(int, memory)))


def meminfo_fields(raw):
    """Preserve the original kernel values and units."""
    fields = {}
    for key in ('MemTotal', 'MemFree', 'MemAvailable'):
        matches = re.findall(r'^'+key+r':[ \t]+([0-9]+) kB$', raw, re.M)
        analysis.require(len(matches) == 1, 'R12 meminfo field missing or repeated')
        fields[key] = {'text': matches[0], 'unit': 'kB'}
    return fields


def linux_memory(observation):
    """Require the documented column order before deriving the project estimates."""
    raw = observation['free_raw']
    values = free_bytes(raw)
    analysis.require(tuple(raw.splitlines()[0].split()) == _COLUMNS
                     and values['free'] == analysis.integer(observation['free_memory_bytes']),
                     'R12 free field layout or byte count differs')
    return {'free_bytes': {key: values[key] for key in ('total', 'used', 'free', 'available')},
            'meminfo_original': meminfo_fields(observation['meminfo_raw'])}
