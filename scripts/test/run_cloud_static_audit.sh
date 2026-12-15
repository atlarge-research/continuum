#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
export PYTHONPATH=.
exec "${PYTHON:-python3}" -B -m scripts.test.static_audit "$@"
