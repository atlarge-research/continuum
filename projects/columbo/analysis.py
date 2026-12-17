"""Bounded offline R03 observations, with explicit input associations and clock holds."""

import argparse
from pathlib import Path
import sys
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

# Direct script invocation needs the repository root before framework imports.
# pylint: disable=wrong-import-position
from modules.benchmarks.analysis import decode, encode, read_input, require
from modules.benchmarks.empty.analysis import PROOF_CAP, analyze
# pylint: enable=wrong-import-position


def main():
    """Read a caller-pinned manifest and emit JSON only, without running any workflow."""
    started, cpu = time.monotonic(), time.process_time()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    path = args.manifest
    require(path.is_absolute() and path.resolve(strict=True) == path, "manifest path must be canonical")
    info = path.lstat()
    raw = read_input(path.parent, {"path": path.name, "bytes": info.st_size,
                                 "sha256": args.sha256}, PROOF_CAP, PROOF_CAP)
    result = analyze(decode(raw), path.parent)
    output = encode(result)
    require(time.monotonic() - started <= 180 and time.process_time() - cpu <= 120,
            "offline analysis execution budget exhausted")
    sys.stdout.buffer.write(output)
    sys.stdout.buffer.flush()
    require(time.monotonic() - started <= 180 and time.process_time() - cpu <= 120,
            "offline analysis finalization budget exhausted")
    return 0 if result["analysis_complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
