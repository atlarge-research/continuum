"""Verify specified runner summaries, or two operational passes for a frozen checkout."""

import argparse
import base64
import csv
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace
from uuid import UUID
import zlib

from infrastructure import replay as guest_replay, replay_evidence


from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import load_lock, prepare_lock
from input.configuration.validation_utils import is_int, is_float_representable_number
from modules.benchmarks.result_bundle import load_result_bundle
from modules.infrastructure.qemu.directed_links import _route_observations, _tc_comparison
from modules.infrastructure.qemu.phase_attempt import _private_bytes
from modules.pilot_execution import _retained_document
from modules.benchmarks.empty import analysis
from scripts.test import static_audit
from scripts.test.support import e2e_utils, scenarios

ROOT = Path(__file__).resolve().parents[2]
TEST_CONFIG_PATH = Path("scripts/test/test_config.json")
CONTROL_PLANE_TRACE_COLUMNS = {column for _, column, _ in analysis.FIELDS}


def _load_json(path):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError(f"{path} contains duplicate fields")
        return obj

    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def read_summary(root, path):
    """Match each row to the runner's indexed files, then recheck its native result."""
    if not path.is_file() or path.resolve(strict=True) != path:
        raise ValueError(f"expected a canonical absolute summary file: {path}")
    summary = _load_json(path)
    stamp = summary["timestamp"]
    if (
        not re.fullmatch(r"\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d", stamp)
        or path.name != f"test_results_{stamp}.json"
    ):
        raise ValueError(f"{path} timestamp differs from its name")
    directory = path.with_suffix("")
    if summary["artifacts_dir"] != str(directory):
        raise ValueError(f"{path} points to a different artifact directory")
    rows = summary["results"]
    if (
        not isinstance(rows, list)
        or not rows
        or any(not is_int(summary[key]) for key in ("total_tests", "passed", "failed"))
        or (summary["total_tests"], summary["passed"], summary["failed"])
        != (len(rows), len(rows), 0)
    ):
        raise ValueError(f"{path} needs all selected executions to pass")

    entries = []
    for index, row in enumerate(rows, 1):
        name = e2e_utils.artifact_stem(row["config_path"])
        folder = directory / f"{index:02d}_{name}"
        for field in ("metadata", "stdout", "stderr"):
            file = folder / ("metadata.json" if field == "metadata" else f"{field}.txt")
            if (
                row[field + "_artifact"] != str(file)
                or not file.is_file()
                or file.resolve(strict=True) != file
            ):
                raise ValueError(f"{folder} has missing or substituted {field}")
        expected = {key: value for key, value in row.items() if key != "metadata_artifact"}
        if _load_json(folder / "metadata.json") != expected:
            raise ValueError(f"{folder} metadata differs from summary")
        duration = row["execution_time"]
        if not is_float_representable_number(duration) or duration < 0:
            raise ValueError(f"{folder} has invalid runtime duration")
        if (
            not isinstance(row["start_time"], str)
            or not row["start_time"]
            or not isinstance(row["parameter_overrides"], dict)
            or not isinstance(row["base_images_rebuilt"], list)
        ):
            raise ValueError(f"{folder} missing or invalid execution details")
        entries.append(_read_canonical_result(root, row))

    return entries


def _read_canonical_result(root, result):
    """Re-read one current invocation, never interpreting a legacy success string as proof."""
    if (
        result.get("success") is not True
        or not is_int(result.get("exit_code"))
        or result["exit_code"] != 0
        or result.get("timed_out") is not False
    ):
        raise ValueError("canonical child failed, timed out or lacks an actual zero exit code")
    if (
        result["execution_contract"] not in ("canonical-v2", "canonical-v3")
        or not re.fullmatch("[0-9a-f]{32}", result["run_id"])
        or UUID(hex=result["run_id"]).version != 4
    ):
        raise ValueError("expected canonical contract and current UUID4")
    directory = Path(result["invocation_directory"])
    if (
        not directory.is_absolute()
        or directory.resolve(strict=True) != directory
        or directory.name != result["run_id"]
    ):
        raise ValueError("invocation directory differs from current UUID")
    lock = _private_bytes(directory / "experiment_lock.json")
    experiment, _plan = load_lock(directory / "experiment_lock.json")
    prepared = prepare_lock(experiment)
    selection = Path(result["config_path"])
    if not selection.is_absolute():
        selection = root / selection
    selection = selection.resolve(strict=True)
    selection.relative_to(root.resolve())
    binding = result["case_binding"]
    historical = result["execution_contract"] == "canonical-v2"
    expected_binding = e2e_utils.canonical_case_mapping(
        str(selection),
        {"experiments": {str(selection): {"experiment": binding["experiment"]}}},
        historical=historical,
    )
    if historical:
        # Preserve the old admitted-path record without giving it current execution
        # authority. The old source/lock/native evidence checks still apply below.
        expected_binding["admission"] = binding["admission"]
    if binding != expected_binding:
        raise ValueError("public selection or private executed experiment identity changed")
    # Include every composed SourceIdentity, even when a changed profile preserves semantics.
    current = prepare_lock(resolve_experiment(Path(binding["experiment"])))
    if prepared.serialized != lock or current.serialized != lock:
        raise ValueError("complete composed prepared lock differs from saved invocation")
    streams = {}
    for name in ("stdout", "stderr"):
        path = Path(result[name + "_artifact"])
        if path.resolve(strict=True) != path:
            raise ValueError("canonical stream path contains a symlink")
        streams[name] = path.read_bytes().decode("utf-8")
        if result.get(name) != streams[name]:
            raise ValueError("canonical summary differs from captured " + name)
    criteria = {}
    config_path = root / TEST_CONFIG_PATH
    if config_path.is_file():
        config = _load_json(config_path)
        criteria.update(config.get("success_detection", {}))
        if selection.parent.name == "benchmark_smoke":
            criteria.update(config["test_suites"]["benchmark_smoke"]["success_detection"])
    context = {
        "prepared": prepared,
        "run_id": result["run_id"],
        "invocation": SimpleNamespace(evidence_root=directory.parent),
        "lock_sha256": result["lock_sha256"],
        "success_detection": {**criteria, "canonical_network_validation": True},
    }
    success, reason, observed = e2e_utils.detect_canonical_success(
        streams["stdout"], streams["stderr"], result["exit_code"], context
    )
    if historical:
        # The current detector verifies the same receipt/lock/native operands but
        # reports its current runner version. Historical version identity was
        # checked above and remains unchanged in the saved and returned record.
        observed = {key: value for key, value in observed.items() if key != "execution_contract"}
    if not success or any(result.get(key) != value for key, value in observed.items()):
        raise ValueError("canonical receipt binding failed: " + reason)
    if experiment.run.required_prior_phase is not None:
        predecessor = _private_bytes(directory / "predecessor_state.json")
        if result.get("predecessor_state_sha256") != _sha256(predecessor):
            raise ValueError("canonical predecessor state handoff differs")
    receipt_path = Path(result["receipt_path"])
    receipt = _load_json(receipt_path)
    if receipt_path.name == "result.json":
        receipt = load_result_bundle(directory)
        if experiment.infrastructure.network.emulation or experiment.provider.config.get("netperf"):
            _check_bundle_network(directory, prepared, receipt)
        if experiment.benchmark.descriptor.name == "empty":
            _check_canonical_trace(directory, receipt)
    if experiment.infrastructure.network.trace_pair is not None:
        pin = (
            receipt["artifacts"]["infrastructure.replay_validation"]
            if receipt_path.name == "result.json"
            else receipt["replay_validation"]
        )
        _check_canonical_replay(
            json.loads(_private_bytes(directory / pin["path"])),
            required=experiment.provider.config["netperf"],
        )
    return SimpleNamespace(
        prepared=prepared, directory=directory, receipt=receipt, result=result, selection=selection
    )


def _check_bundle_network(directory, prepared, receipt):
    """Match benchmark placement and, on continuation, the authenticated software seed."""

    def artifact(role):
        return directory / receipt["artifacts"][role]["path"]

    retained = prepared.experiment.run.required_prior_phase is not None
    role = "retained.network_validation" if retained else "infrastructure.network_validation"
    report = _load_json(artifact(role))
    guests = report["bindings"]
    if retained:
        guests = _load_json(artifact("retained.retained.software_state.json"))["guests"]
    links = e2e_utils.check_network_observations(prepared, report, guests)
    names = {row["vm_id"]: row["name"] for row in guests}
    if len(names) != len(guests) or any(
        names[row["vm_id"]] != row["guest_name"] for row in receipt["placements"]
    ):
        raise ValueError("canonical network bindings differ from benchmark placement")
    if not retained:
        return

    leg = _load_json(artifact("retained.retained.software_leg.json"))
    seed = artifact("retained.retained.software_network_validation.json").read_bytes()
    pin = {"path": "network_validation.json", "size": len(seed), "sha256": _sha256(seed)}
    if leg["network_validation"] != pin or report["prior_validation_sha256"] != pin["sha256"]:
        raise ValueError("retained network baseline differs from the software leg")
    prior = json.loads(seed)
    e2e_utils.check_network_observations(prepared, prior, guests)
    launch = SimpleNamespace(
        links=links, config={"qemu_netperf": prepared.experiment.provider.config["netperf"]}
    )
    if (
        report["mode"] != "retained"
        or prior["interfaces"] != report["interfaces"]
        or report["retained_route_comparison"] != "identical_prior_observations"
        or _route_observations(launch, prior) != _route_observations(launch, report)
    ):
        raise ValueError("retained routes differ from the software leg")
    before, initial = _tc_comparison(prior["effective_tc"])
    after, current = _tc_comparison(report["effective_tc"])
    if before != after or initial.keys() != current.keys():
        raise ValueError("retained traffic-control observations changed")
    counters = [
        {
            "vm_id": key[0],
            "qdisc_ordinal": key[1],
            "handle": key[2],
            "field": "htb.options.direct_packets_stat",
            "prior": value,
            "current": current[key],
        }
        for key, value in initial.items()
    ]
    expected = (
        "prior_observations_except_htb_packet_counter"
        if counters
        else "identical_prior_observations"
    )
    if report["retained_tc_comparison"] != expected or report["ignored_tc_counters"] != counters:
        raise ValueError("retained traffic-control counter comparison differs")


def _sha256(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _check_canonical_replay(report, *, required):
    """Verify finalized embedded native proof without original guest paths or captures."""
    if (
        report.get("status") != "complete"
        or report.get("cleanup") != "verified"
        or not report.get("endpoints")
        or any(entry.get("cleanup") != "verified" for entry in report["endpoints"])
    ):
        raise ValueError("replay lacks finalized ordinary cleanup")
    entries = report.get("finite_validation", [])
    if not required and not entries:
        return  # The ordinary unlogged default has no direct finite qualification claim.
    if (
        not entries
        or {entry["vm_id"] for entry in entries}
        != {entry["vm_id"] for entry in report["endpoints"]}
        or len(entries) != len(report["endpoints"])
    ):
        raise ValueError("replay finite proof does not cover its exact endpoints")
    encoded = 0
    for entry in entries:
        if (
            entry.get("cleanup") != "verified"
            or entry["specification"].get("validation") is not True
        ):
            raise ValueError("replay finite invocation cleanup or scope differs")
        context = guest_replay.Replay(entry["specification"])
        ready, final = entry["observer_ready"], entry["observer_final"]
        if (
            ready.get("ready") is not True
            or ready.get("invocation_id") != context.invocation_id
            or ready.get("spec_sha256") != context.digest
            or ready.get("lease_seconds") != 60
        ):
            raise ValueError("replay capture attachment differs")
        if (
            final.get("status") != "ok"
            or final.get("result", {}).get("stopped") is not True
            or final["result"].get("spec_sha256") != context.digest
        ):
            raise ValueError("replay owned cleanup acknowledgement differs")
        (ordinary,) = (row for row in report["endpoints"] if row["vm_id"] == entry["vm_id"])
        comparable = lambda spec: {
            key: value
            for key, value in spec.items()
            if key not in ("invocation_id", "validation", "traces")
        }
        if (
            ordinary["specification"].get("validation", False) is not False
            or comparable(ordinary["specification"]) != comparable(entry["specification"])
            or any(
                ordinary["specification"]["traces"][direction]["sha256"]
                != entry["specification"]["traces"][direction]["sha256"]
                for direction in ("uplink", "downlink")
            )
        ):
            raise ValueError("finite replay build, traces or routes differ from ordinary replay")
        files = entry["raw_files"]
        if set(files) != {
            "uplink.log",
            "downlink.log",
            "physical.pcap",
            "tun.pcap",
            "physical.stderr",
            "tun.stderr",
            "observation.json",
        }:
            raise ValueError("replay finalized native file set is incomplete")
        raw = {}
        for name, row in files.items():
            encoded += len(row["gzip_base64"])
            if encoded > 8 * 1024 * 1024:
                raise ValueError("replay portable encoded byte cap")
            decoder = zlib.decompressobj(31)
            try:
                body = decoder.decompress(
                    base64.b64decode(row["gzip_base64"], validate=True), replay_evidence.CAP
                )
            except zlib.error as exc:
                raise ValueError("invalid compressed native replay body") from exc
            if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
                raise ValueError("replay native body is not a single complete gzip stream")
            if (
                not is_int(row["bytes"])
                or not 0 < len(body) == row["bytes"] < replay_evidence.CAP
                or hashlib.sha256(body).hexdigest() != row["sha256"]
            ):
                raise ValueError("replay native body is corrupt, partial or oversized")
            raw[name] = body
        for name in ("physical.stderr", "tun.stderr"):
            if re.findall(rb"^([0-9]+) packets dropped by kernel$", raw[name], re.MULTILINE) != [
                b"0"
            ]:
                raise ValueError("replay native capture drop accounting is absent or nonzero")
        observation = json.loads(raw["observation.json"])
        observation.update(
            endpoint=str(context.address.ip),
            management=entry["specification"]["management_destinations"],
            proof_start=entry["proof_start"],
            proof_end=entry["proof_end"],
        )

        def parsed(snapshot, context=context, tun=observation["tun"]):
            counters = replay_evidence.counters(
                snapshot["raw"],
                context.comment,
                context.targets,
                context.interface,
                tun,
            )
            return {**snapshot, "counters": counters}

        for name in ("before", "after", "proof_start", "proof_end"):
            observation[name] = parsed(observation[name])
        scope = entry["proof"].get("physical_scope")
        policy = {}
        if "physical_scope" in entry["proof"]:
            if scope != {"policy": "selected-routes-v1", "targets": sorted(context.targets)}:
                raise ValueError("replay physical scope differs from configured routes")
            observation["endpoint_network"] = str(context.address.network)
            policy["targets"] = tuple(context.targets)
        actual = replay_evidence.prove(
            raw,
            observation,
            entry["exchanges"],
            entry["management"],
            parsed(entry["guard_before"]),
            parsed(entry["guard_after"]),
            **policy,
        )
        if json.loads(json.dumps(actual)) != entry["proof"]:
            raise ValueError("replay finite proof differs from exact finalized native inputs")


def _check_canonical_trace(directory, receipt):
    """Re-analyze exact R03 operands; clock-held collection cannot qualify strict timing."""
    artifacts = receipt["artifacts"]
    manifest_path = directory / artifacts["manifest.json"]["path"]

    def bounded(path, cap):
        with path.open("rb") as stream:
            raw = stream.read(cap + 1)
        if len(raw) > cap:
            raise ValueError("R03 analysis document exceeds its existing byte cap")
        return analysis.decode(raw)

    annotated = bounded(directory / artifacts["annotated.json"]["path"], analysis.OUTPUT_CAP)
    collection = bounded(directory / artifacts["collection.json"]["path"], analysis.PROOF_CAP)
    if (
        not isinstance(collection, dict)
        or set(collection) != {"errors", "complete"}
        or collection["complete"] is not True
        or collection["errors"] != []
    ):
        raise ValueError("R03 native collection is incomplete or held")
    actual = analysis.analyze(bounded(manifest_path, analysis.PROOF_CAP), manifest_path.parent)
    actual["native_collection_holds"] = collection["errors"]
    if (
        not actual.get("analysis_complete")
        or actual.get("holds")
        or actual != annotated
        or len(actual.get("timings", [])) != 6
    ):
        raise ValueError("R03 trace analysis remains incomplete or held")
    expected = {row["column"]: row["offset_seconds"] for row in actual["timings"]}
    if set(expected) != set(CONTROL_PLANE_TRACE_COLUMNS) or any(
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
        for value in expected.values()
    ):
        raise ValueError("R03 requires six finite nonnegative offsets")
    with (directory / artifacts["timings.csv"]["path"]).open(
        encoding="utf-8", newline=""
    ) as stream:
        rows = list(csv.DictReader(stream))
    if len(rows) != 1 or set(rows[0]) != set(expected):
        raise ValueError("R03 timing CSV must contain its exact six-event row")
    if any(
        not math.isfinite(float(rows[0][key])) or float(rows[0][key]) != value
        for key, value in expected.items()
    ):
        raise ValueError("R03 timing CSV differs from exact native re-analysis")


def _check_canonical_retained_chain(entries):
    """Bind the three immutable phase observations and the final guarded transaction."""
    first, software, benchmark = entries
    directories = [entry.directory for entry in entries]
    locks = [_private_bytes(path / "experiment_lock.json") for path in directories]
    initial = _private_bytes(first.directory / "deployment_state.json")
    installed = _private_bytes(software.directory / "deployment_state.json")
    for entry, prior_state, prior_lock in (
        (software, initial, locks[0]),
        (benchmark, installed, locks[1]),
    ):
        if (
            _private_bytes(entry.directory / "predecessor_state.json") != prior_state
            or _private_bytes(entry.directory / "predecessor_lock.json") != prior_lock
            or entry.result.get("predecessor_state_sha256") != _sha256(prior_state)
        ):
            raise ValueError("retained predecessor differs from the preceding immutable leg")
    states = [json.loads(raw) for raw in (initial, installed)]
    deployment_id = str(UUID(hex=first.result["run_id"]))
    fingerprint = first.prepared.resume_fingerprint
    if (
        any(state["deployment_id"] != deployment_id for state in states)
        or states[0]["guests"] != states[1]["guests"]
        or any(entry.prepared.resume_fingerprint != fingerprint for entry in entries)
        or any(
            entry.prepared.experiment.provider.config["base_path"]
            != first.prepared.experiment.provider.config["base_path"]
            for entry in entries
        )
    ):
        raise ValueError("retained deployment, guests, base or resume fingerprint changed")
    retained = benchmark.directory / "retained"
    if _private_bytes(retained / "software_state.json") != installed or _private_bytes(
        retained / "software_leg.json"
    ) != _private_bytes(software.directory / "retained_leg.json"):
        raise ValueError("final bundle does not bind this retained software observation")
    for phase, started_name, completed_name, prior_state, prior_lock, lock in (
        (
            "software",
            "software_attempt.json",
            "software_attempt_completed.json",
            initial,
            locks[0],
            locks[1],
        ),
        (
            "benchmark",
            "benchmark_attempt.json",
            "benchmark_attempt_completed.json",
            installed,
            locks[1],
            locks[2],
        ),
    ):
        started_raw, started = _retained_document(retained / started_name)
        _completed_raw, completed = _retained_document(retained / completed_name)
        expected_started = {
            "kind": "ContinuumPhaseAttempt",
            "schema_version": 1,
            "status": "started",
            "deployment_id": deployment_id,
            "phase": phase,
            "resume_fingerprint": fingerprint,
            "predecessor_state_sha256": _sha256(prior_state),
            "predecessor_lock_sha256": _sha256(prior_lock),
            "intended_lock_sha256": _sha256(lock),
            "same_source_revision": "operator-precondition",
        }
        expected_completed = {
            "kind": "ContinuumPhaseAttemptCompletion",
            "schema_version": 1,
            "status": "completed",
            "started_sha256": _sha256(started_raw),
            "deployment_id": deployment_id,
            "phase": phase,
            "resume_fingerprint": fingerprint,
            "lock_sha256": _sha256(lock),
        }
        if (
            set(started) != set(expected_started) | {"attempt_id"}
            or not is_int(started.get("schema_version"))
            or str(UUID(started["attempt_id"])) != started["attempt_id"]
            or any(started.get(key) != value for key, value in expected_started.items())
        ):
            raise ValueError("retained guarded phase attempt differs")
        if (
            not is_int(completed.get("schema_version"))
            or set(completed) != set(expected_completed) | {"state_sha256"}
            or any(completed.get(key) != value for key, value in expected_completed.items())
            or not re.fullmatch("sha256:[0-9a-f]{64}", completed["state_sha256"])
        ):
            raise ValueError("retained guarded phase attempt or completion differs")
        if phase == "software" and completed["state_sha256"] != _sha256(installed):
            raise ValueError("retained guarded software state differs")
    _raw, transaction = _retained_document(retained / "transaction.json")
    if (
        transaction
        != {
            "delete_requested": True,
            "deployment_teardown": "succeeded",
            "attempt_armed": True,
            "phase_completed": "benchmark",
            "primary_failure_type": None,
            "cleanup_failures": [],
            "uncertain_resources": [],
        }
        or transaction.get("delete_requested") is not True
        or transaction.get("attempt_armed") is not True
    ):
        raise ValueError("final retained transaction lacks successful guarded teardown")


def _check_audit(root, report, revision):
    """Only the latest completed, source-matched extended audit can precede both passes."""
    directory = root / static_audit.REPORTS
    if (
        report.parent != directory
        or not report.is_file()
        or report.resolve() != report
        or report != max(directory.glob("cloud_static_audit_*.json"))
    ):
        raise ValueError("use the latest static audit in this checkout")
    data = _load_json(report)
    start, finish = data["started_ns"], data["finished_ns"]
    if (
        not is_int(start)
        or not is_int(finish)
        or not 0 < start < finish <= time.time_ns()
        or report.name != f"cloud_static_audit_{start}.json"
    ):
        raise ValueError("audit time or report name mismatch")
    if (
        data["checkout"] != str(root)
        or data["revision"] != revision
        or data["final_revision"] != revision
    ):
        raise ValueError("audit time, checkout or revision mismatch")
    python = data["python"]
    if not Path(python).is_absolute():
        raise ValueError("missing absolute audit interpreter")
    for group, commands in (
        ("required", static_audit.REQUIRED),
        ("informational", static_audit.LINT),
    ):
        checks = data[group]
        if checks.keys() != commands.keys():
            raise ValueError("need a complete --extended audit")
        for key, command in commands.items():
            check = checks[key]
            if command[0] == sys.executable:
                command = [python, *command[1:]]
            if check["command"] != command or not is_int(check["exit"]):
                raise ValueError(f"inconsistent static check: {key}")
            if group == "required" and check["exit"] != 0:
                raise ValueError(f"failed static check: {key}")

    return finish


def _check_pass(root, base, revision, previous, run_ids):
    """Each fresh pass contains exactly one successful summary per child, in runner order."""
    if base.resolve(strict=True) != base:
        raise ValueError("pass root must be canonical and absolute")
    pass_ids = set()
    for scenario, cases in scenarios.OPERATIONAL_CASES.items():
        workspace = base / scenario
        summaries = list((workspace / ".continuum/test_results").glob("test_results_*.json"))
        if len(summaries) != 1:
            raise ValueError(f"{workspace} requires exactly one runner summary")
        entries = read_summary(root, summaries[0])
        if tuple(entry.selection for entry in entries) != tuple(root / case for case in cases):
            raise ValueError(f"{workspace} has missing, extra or reordered cases")
        for index, entry in enumerate(entries):
            result = entry.result
            run_id = result["run_id"]
            launch = result["operational"]
            pass_id = UUID(launch["pass_id"])
            pass_ids.add(pass_id)
            if (
                pass_id.version != 4
                or launch["checkout"] != str(root)
                or launch["revision"] != revision
                or launch["final_revision"] != revision
                or result["execution_contract"] != "canonical-v3"
            ):
                raise ValueError(f"{run_id} lacks matching current source or runner")
            start, finish = launch["started_ns"], launch["finished_ns"]
            if (
                not is_int(start)
                or not is_int(finish)
                or not previous <= start < finish <= time.time_ns()
            ):
                raise ValueError(f"{run_id} overlaps or predates the preceding check")
            previous = finish
            options = entry.prepared.experiment.provider.config
            if (
                run_id in run_ids
                or entry.directory != base / (scenario + "-results") / run_id
                or Path(options["base_path"]) != workspace
                or options["delete_on_exit"] is not (index == len(entries) - 1)
            ):
                raise ValueError(f"{run_id} reused or wrong workspace, invocation or teardown")
            run_ids.add(run_id)
        if scenario == scenarios.BENCHMARK:
            _check_canonical_retained_chain(entries)
    if len(pass_ids) != 1:
        raise ValueError("mixed operational runs within one pass")
    return pass_ids.pop(), previous


def check_candidate(root, report, passes):
    """Validate the operational gate only. Publication and research gates remain separate."""
    revision = static_audit.clean_revision(root)
    if not revision:
        raise ValueError("candidate verification requires a clean live checkout")
    if len(passes) != 2 or passes[0] == passes[1]:
        raise ValueError("supply two distinct pass roots in execution order")
    previous = _check_audit(root, report, revision)
    run_ids = set()
    first, previous = _check_pass(root, passes[0], revision, previous, run_ids)
    second, _ = _check_pass(root, passes[1], revision, previous, run_ids)
    if first == second or len(run_ids) != 12 or static_audit.clean_revision(root) != revision:
        raise ValueError("require two passes and twelve invocations on one unchanged revision")


def main():
    """Never infer success from an empty directory or a documentation status."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--candidate",
        type=Path,
        metavar="AUDIT.json",
        help="check the static report and two operational pass directories",
    )
    parser.add_argument("paths", type=Path, nargs="+", help="absolute summaries or pass roots")
    args = parser.parse_args()
    try:
        if args.candidate:
            check_candidate(ROOT, args.candidate, args.paths)
            print("Verified static checks and two operational passes. Other gates remain separate.")
        else:
            for path in args.paths:
                entries = read_summary(ROOT, path)
                print(f"{path}: verified {len(entries)} saved result(s), no candidate claim")
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        OverflowError,
        RuntimeError,
    ) as error:
        print(f"Result verification failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
