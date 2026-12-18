"""Host smoke selections and dispatch, shared by live runs and evidence readers."""

import os
from pathlib import Path
import signal
import subprocess
import sys
from uuid import uuid4


_ROOT = Path(__file__).resolve().parents[3]
FRESH = ("infra_one_vm", "software_k8s_two_vm", "network_netperf_two_vm")
BENCHMARK = "benchmark_k8s_resume"
_LEGS = {
    f"{BENCHMARK}_infra": "configs/experiments/benchmark_smoke/01_infra_k8s_three_vm.yaml",
    f"{BENCHMARK}_software": "configs/experiments/benchmark_smoke/02_software_k8s_three_vm.yaml",
    f"{BENCHMARK}_application": (
        "configs/experiments/benchmark_smoke/03_application_k8s_image_classification.yaml"
    ),
}
# Preserve relative spellings and order for private manifests and historical checkout roots.
OPERATIONAL_CASES = {
    **{name: (f"configs/experiments/smoke/{name}.yaml",) for name in FRESH},
    BENCHMARK: tuple(_LEGS.values()),
}
NETWORK_CASE = _ROOT / "configs/experiments/network_validation/bench_net_4g.yaml"
MONITORING_CASE = _ROOT / "configs/experiments/parity/qemu_k8s_nobench/09_kubernetes_nobench.yaml"
_STANDALONE = {
    "network_validation": (NETWORK_CASE,),
    "qemu_k8s_nobench_parity": (MONITORING_CASE,),
}
FIXED_SUITES = {
    "benchmark_smoke": tuple(_ROOT / path for path in OPERATIONAL_CASES[BENCHMARK]),
    **_STANDALONE,
}


def _launch(name, manifest, delete):
    if name in FRESH:
        selection = ("--config", OPERATIONAL_CASES[name][0])
    elif name in _LEGS:
        selection = ("--config", _LEGS[name])
    elif name == BENCHMARK:
        selection = ("--suite", "benchmark_smoke")
    elif name in _STANDALONE and manifest:
        selection = ("--suite", name)
    else:
        raise ValueError(f"Unsupported smoke scenario: {name}")

    root = Path(os.environ["CONTINUUM_SMOKE_BASE_ROOT"])
    base = root / (BENCHMARK if name in _LEGS else name)
    cache = root / ".cache" / name / "mplconfig"
    if cache.resolve() != cache:
        raise ValueError(f"Redirected smoke cache: {cache}")
    cache.mkdir(parents=True, exist_ok=True)
    cache.chmod(0o750)
    env = dict(os.environ, MPLCONFIGDIR=str(cache),
               CONTINUUM_TEST_RESULTS_DIR=str(base / ".continuum/test_results"))
    args = [env["CONTINUUM_SMOKE_PYTHON"], "scripts/test/run_tests.py", *selection,
            "--base-path", str(base)]
    if manifest:
        args.extend(("--manifest", manifest))
    if delete:
        args.append("--delete-on-exit")
    os.execve(args[0], args, env)


def _sequence(names, manifest, wrapper):
    # The runner owns a separate CLI process group. Let it finish cleanup on cancellation.
    cancelled = None

    def cancel(signum, _frame):
        nonlocal cancelled
        cancelled = cancelled or signum

    signal.signal(signal.SIGINT, cancel)
    signal.signal(signal.SIGTERM, cancel)
    env = dict(os.environ, CONTINUUM_REPO_ROOT=os.getcwd())
    for name in names:
        if cancelled:
            return 128 + cancelled
        print(f"\n=== Running smoke scenario: {name} ===", flush=True)
        # Recheck the launcher and canonical runtime paths after each child.
        args = ["/bin/sh", wrapper, name]
        if manifest:
            args.extend(("--manifest", manifest))
        if name in FRESH:
            args.append("--delete-on-exit")
        if cancelled:
            return 128 + cancelled
        with subprocess.Popen(args, env=env) as child:
            while not cancelled and child.returncode is None:
                try:
                    child.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    continue
            if cancelled:
                child.send_signal(cancelled)
                child.wait()
            # Preserve a cleanup failure even if we also received a cancellation.
            code = child.returncode
            if code:
                return code if code > 0 else 128 - code
    return 128 + cancelled if cancelled else 0


def _main(name, manifest, delete, wrapper):
    if name == "operational_regression":
        os.environ["CONTINUUM_OPERATIONAL_PASS"] = str(uuid4())
        print("\n=== Running smoke scenario: phase_smoke_matrix ===", flush=True)
        return _sequence(OPERATIONAL_CASES, manifest, wrapper)
    if name == "phase_smoke_matrix":
        return _sequence(FRESH, manifest, wrapper)
    _launch(name, manifest, delete)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(_main(*sys.argv[1:]))
    except (OSError, ValueError) as error:
        sys.exit(str(error))
