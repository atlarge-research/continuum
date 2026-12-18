"""Materialize the selected FAST Figure 6 and 7 operator inputs without running them."""

import argparse
from pathlib import Path
from string import Template


_FIGURE6 = {f'r01-f06-lat{delay:03d}-cpu{cpu:03d}': (delay, cpu)
            for delay in range(0, 101, 10) for cpu in (50, 100, 200, 400, 800)}
_FIGURE7 = {f'r01-f07-knative-ep{count}-cpu{cpu}': (count, cpu)
            for count in (1, 2, 4, 8) for cpu in (2, 4, 8)}


def render(identity):
    """Return canonical YAML bytes for one selected cell."""
    if identity in _FIGURE6:
        delay, cpu = _FIGURE6[identity]
        overrides = (f'\n      cloud_endpoint_latency_avg: {delay}'
                     f'\n      cloud_endpoint_latency_var: {delay // 10}' if delay else ' {}')
        path = Path(__file__).with_name('figure6.yaml.in')
        values = {'delay': delay, 'cpu': f'{cpu:03d}', 'budget': f'{cpu / 100:g}',
                  'emulation': 'true' if delay else 'false', 'overrides': overrides}
    elif identity in _FIGURE7:
        count, cpu = _FIGURE7[identity]
        path = Path(__file__).with_name('figure7.yaml.in')
        values = {'publishers': count, 'cpu': cpu, 'controller_memory': cpu + 2}
    else:
        raise ValueError(f'Unknown FAST Figure 6 or 7 case {identity!r}')
    template = Template(path.read_text(encoding='utf-8'))
    return template.substitute(identity=identity, **values).encode('utf-8')


def main():
    """Write all 67 inputs in a new private directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, help='new directory for the 67 YAML files')
    target = parser.parse_args().directory
    try:
        target.mkdir(mode=0o700)
        for identity in (*_FIGURE6, *_FIGURE7):
            with (target / (identity + '.yaml')).open('xb') as output:
                output.write(render(identity))
    except OSError as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
