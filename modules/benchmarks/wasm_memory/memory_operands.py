"""Read the Linux memory fields used for R12 estimates."""

import re

from modules.benchmarks import analysis

_COLUMNS = ('total', 'used', 'free', 'shared', 'buff/cache', 'available')


def linux_memory(observation):
    """Preserve native units and reject a different or ambiguous Linux field layout."""
    lines = observation['free_raw'].splitlines()
    memory, = (line.split()[1:] for line in lines if line.startswith('Mem:'))
    analysis.require(tuple(lines[0].split()) == _COLUMNS and len(memory) == len(_COLUMNS)
                     and all(value.isdecimal() for value in memory)
                     and int(memory[2]) == observation['free_memory_bytes'],
                     'R12 free field layout or byte count differs')
    values = dict(zip(_COLUMNS, map(int, memory)))
    meminfo = {}
    for key in ('MemTotal', 'MemFree', 'MemAvailable'):
        matches = re.findall(r'^'+key+r':[ \t]+([0-9]+) kB$', observation['meminfo_raw'], re.M)
        analysis.require(len(matches) == 1, 'R12 meminfo field missing or repeated')
        meminfo[key] = {'text': matches[0], 'unit': 'kB'}
    return {'free_bytes': {key: values[key] for key in ('total', 'used', 'free', 'available')},
            'meminfo_original': meminfo}
