"""Kata guest identity, pinned package versions and the guest storage helper."""

import importlib.util
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT/'roles/resource_manager/kata_containers/files/devmapper.py'
GUEST = 'a0000000-0000-0000-0000-000000000001'
OWNER = 'software.module:kata'
PACKAGES = ['docker-ce=5:26.1.3-1~ubuntu.22.04~jammy',
            'docker-ce-cli=5:26.1.3-1~ubuntu.22.04~jammy', 'containerd.io=1.7.27-1']


def helper():
    """Load the exact file copied to the guest, without executing its entry point."""
    spec = importlib.util.spec_from_file_location('guest_devmapper', HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
