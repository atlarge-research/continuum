"""Unit tests for local release evidence artifact checks."""

# pylint: disable=duplicate-code,missing-class-docstring,missing-function-docstring
# pylint: disable=too-many-arguments,too-many-lines,too-many-public-methods

# Exercise the reader's internal boundaries with the same fixtures as the producers.
# pylint: disable=protected-access,import-outside-toplevel
import json
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import UUID, uuid4

from scripts.test import check_results, static_audit
from scripts.test.support import e2e_utils
from tests.unit.pilot_fixtures import pilot_case


def _legacy(report):
    """Write the previous absolute-path, inline format from a real runner output."""
    summary = json.loads(report.read_bytes())
    summary.pop("schema_version")
    summary["artifacts_dir"] = str(report.with_suffix(""))
    for row in summary["results"]:
        for name in ("stdout", "stderr", "metadata"):
            field = name + "_artifact"
            path = report.parent / row[field]
            row[field] = str(path)
            if name != "metadata":
                row[name] = path.read_bytes().decode("utf-8")
                row.pop(name + "_sha256")
        _metadata(row, report)
    report.write_text(json.dumps(summary), encoding="utf-8")


def _metadata(row, report):
    path = report.parent / row["metadata_artifact"]
    path.write_text(json.dumps({key: value for key, value in row.items()
                                if key != "metadata_artifact"}), encoding="utf-8")


class CanonicalReleaseEvidenceTests(unittest.TestCase):
    """Exercise saved normal-producer receipts at the release-reader boundary."""

    def phase(self, *, network=False, stderr=""):
        from input.configuration.resolve_experiment import resolve_experiment
        from input.configuration.resolved_lock import prepare_lock

        fixture = pilot_case(self)
        original = fixture.fresh_case(software=False, delete=True, network=network)
        private = original.with_name("operator.yaml")
        private.write_bytes(original.read_bytes())
        import yaml

        selection = fixture.root / "configs/experiments/parity/qemu/01.yaml"
        selection.parent.mkdir(parents=True)
        public = yaml.safe_load(original.read_bytes())
        for kind in ("environment", "software"):
            (selection.parent / ("fixture-" + kind + ".yaml")).write_bytes(
                Path(public["use"][kind]).read_bytes()
            )
            public["use"][kind] = "fixture-" + kind
        selection.write_text(yaml.safe_dump(public))
        if network:
            from tests.unit.test_qemu_directed_links import QemuDirectedLinksTests
            from modules.infrastructure.qemu import directed_links

            transport_fixture = QemuDirectedLinksTests()
            launch = SimpleNamespace(
                links=fixture.launch.links,
                owner=mock.Mock(),
                config={
                    "qemu_netperf": True,
                    "infrastructure": {"base_path": str(fixture.root / "capture")},
                },
            )
            transport_fixture.transport(launch)
            transport = launch.owner.process.side_effect

            def probes(config, argv, **kwargs):
                if argv[0] == "netperf":
                    return [(["1,90000,100000,1,2,3,4,5" if "TCP_RR" in argv else "6.5"], [])]
                return transport(config, argv, **kwargs)

            launch.owner.process.side_effect = probes
            with mock.patch.object(directed_links, "_Netserver"):
                fixture.network_capture_data = directed_links.apply(
                    launch, fixture.deployment
                ).read_bytes()
            config = fixture.root / "scripts/test/test_config.json"
            config.parent.mkdir(parents=True)
            config.write_text(
                json.dumps({"success_detection": {"canonical_network_validation": True}})
            )
        completed = fixture.invoke(installed_runtime=True, source=private)
        prepared = prepare_lock(resolve_experiment(private))
        context = {
            "prepared": prepared,
            "run_id": completed.directory.name,
            "evidence_root": fixture.evidence,
            "lock_sha256": "sha256:" + hashlib.sha256(prepared.serialized).hexdigest(),
        }
        stdout = str(completed.directory / "phase_leg.json") + "\n"
        success, reason, observed = e2e_utils.detect_canonical_success(stdout, stderr, 0, context)
        self.assertTrue(success, reason)
        binding, _ = e2e_utils.resolve_canonical_case(
            str(selection), {"experiments": {str(selection): {"experiment": str(private)}}}
        )
        result = {
            "config_path": selection.relative_to(fixture.root).as_posix(),
            "success": True,
            "exit_code": 0,
            "success_reason": reason,
            "start_time": "2026-11-17 04:00:00",
            "execution_time": 1.0,
            "timed_out": False,
            "base_images_rebuilt": [],
            "parameter_overrides": {},
            "stdout": stdout,
            "stderr": stderr,
            "invocation_directory": str(completed.directory),
            "case_binding": binding,
            **observed,
        }
        report = Path(
            e2e_utils.save_test_results([result], str(fixture.base / ".continuum/test_results"))
        )
        return fixture, report

    def test_summary_returns_the_phase_receipt_that_passed_validation(self):
        from modules import pilot_execution

        fixture, report = self.phase()
        validate = pilot_execution.read_fresh_phase_result

        def replace_after_validation(directory, prepared, *, run_id):
            receipt = validate(directory, prepared, run_id=run_id)
            (directory / "phase_leg.json").write_text(json.dumps(
                {**receipt, "temporary_resource_cleanup": "failed"}
            ))
            return receipt

        with mock.patch.object(
            pilot_execution, "read_fresh_phase_result", replace_after_validation
        ):
            entry = check_results.read_summary(fixture.root, report)[0]
        self.assertEqual(entry.receipt["temporary_resource_cleanup"], "verified")
        with self.assertRaises(ValueError):
            check_results.read_summary(fixture.root, report)

    def test_actual_canonical_phase_summary_and_all_source_identities(self):
        fixture, report = self.phase()
        self.assertEqual(len(check_results.read_summary(fixture.root, report)), 1)
        # A comment-only change preserves semantic equivalence but changes the source hash.
        with (fixture.root / "environment.yaml").open("a") as stream:
            stream.write("\n# changed after execution\n")
        with self.assertRaisesRegex(ValueError, "complete composed prepared lock"):
            check_results.read_summary(fixture.root, report)

    def test_replay_compares_lock_from_the_validated_private_profile(self):
        fixture, report = self.phase()
        profile = fixture.root / "environment.yaml"
        saved = profile.read_bytes()
        profile.write_bytes(saved + b"\n# different profile\n")
        compare = e2e_utils.resolve_canonical_case

        def restore_after_comparison(*args, **kwargs):
            result = compare(*args, **kwargs)
            profile.write_bytes(saved)
            return result

        with (
            mock.patch.object(e2e_utils, "resolve_canonical_case", restore_after_comparison),
            self.assertRaisesRegex(ValueError, "complete composed prepared lock"),
        ):
            check_results.read_summary(fixture.root, report)

    def test_saved_zero_exit_rechecks_host_outcomes_even_when_all_stream_copies_agree(self):
        fixture, report = self.phase()
        original = check_results.read_summary(fixture.root, report)[0].result
        for stream in ("stdout", "stderr"):
            for counter in ("failed", "unreachable"):
                # Reproduce a writer marking a real receipt with a bad recap successful.
                row = {k: v for k, v in original.items() if not k.endswith("_artifact")}
                row[stream] = f"node : ok=1 changed=0 {counter}=1\n" + row[stream]
                target = fixture.root / stream / counter
                saved = Path(e2e_utils.save_test_results([row], str(target)))
                for legacy in (False, True):
                    with self.subTest(stream=stream, counter=counter, legacy=legacy):
                        if legacy:
                            _legacy(saved)
                        with self.assertRaisesRegex(ValueError, "Ansible.*" + stream):
                            check_results.read_summary(fixture.root, saved)

    def test_legacy_replay_still_requires_matching_inline_output(self):
        fixture, report = self.phase(stderr="earlier\r\n")
        _legacy(report)
        entries = check_results.read_summary(fixture.root, report)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.result["stderr"], "earlier\r\n")
        (report.parent / entry.result["stderr_artifact"]).write_bytes(b"earlier\n")
        with self.assertRaisesRegex(ValueError, "captured stderr"):
            check_results.read_summary(fixture.root, report)

    def test_stream_format_and_bound_paths_cannot_be_substituted(self):
        fixture, report = self.phase(stderr="first\r\n")
        raw = report.read_bytes()
        for version in (None, True, 2.0, 3, "2", "missing"):
            data = json.loads(raw)
            if version == "missing":
                del data["schema_version"]
            else:
                data["schema_version"] = version
            report.write_text(json.dumps(data), encoding="utf-8")
            with self.subTest(version=version), self.assertRaises(ValueError):
                check_results.read_summary(fixture.root, report)
        row = json.loads(raw)["results"][0]
        path = row["stdout_artifact"]
        for key, value in (
            ("stdout_artifact", str(report.parent / path)),
            ("stdout_artifact", "./" + path),
            ("stdout_artifact", path.replace("/", "//")),
            ("stdout_artifact", row["stderr_artifact"]),
            ("stdout_sha256", None), ("stderr_sha256", "sha256:" + "f" * 64),
            ("stdout", ""), ("error", "failed"), ("failure_class", "timeout"),
            ("success_reason", "skipped"),
        ):
            data = json.loads(raw)
            row = data["results"][0]
            if value is None:
                del row[key]
            else:
                row[key] = value
            _metadata(row, report)
            report.write_text(json.dumps(data), encoding="utf-8")
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                check_results.read_summary(fixture.root, report)

    def test_metadata_keeps_boolean_and_numeric_roles_distinct(self):
        fixture, report = self.phase()
        row, = json.loads(report.read_bytes())["results"]
        for field, value in (("exit_code", False), ("timed_out", 0), ("success", 1)):
            _metadata({**row, field: value}, report)
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "metadata"):
                check_results.read_summary(fixture.root, report)

    def test_network_and_cleanup_are_verified_without_any_document(self):
        fixture, report = self.phase(network=True)
        with mock.patch.object(
            e2e_utils, "check_network_observations", wraps=e2e_utils.check_network_observations
        ) as native:
            entry = check_results.read_summary(fixture.root, report)[0]
            native.assert_called_once()

        receipt = Path(entry.result["receipt_path"])
        payload = json.loads(receipt.read_bytes())
        payload["temporary_resource_cleanup"] = "failed"
        from input.configuration.runtime_receipt import canonical_json

        receipt.write_bytes(canonical_json(payload) + b"\n")
        with self.assertRaises(ValueError):
            check_results.read_summary(fixture.root, report)

    def test_canonical_bundle_network_claim_rechecks_actual_native_report(self):
        fixture, report = self.phase(network=True)
        reader = check_results
        entries = reader.read_summary(fixture.root, report)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        directory = fixture.root / "bundle-native"
        directory.mkdir()
        raw = (entry.directory / "network_validation.json").read_bytes()
        (directory / "network_validation.json").write_bytes(raw)
        report = json.loads(raw)
        receipt = {
            "artifacts": {"infrastructure.network_validation": {"path": "network_validation.json"}},
            "placements": [
                {"vm_id": row["vm_id"], "guest_name": row["name"]} for row in report["bindings"]
            ],
        }
        reader._check_bundle_network(directory, entry.prepared, receipt)
        report["measurements"] = []
        (directory / "network_validation.json").write_text(json.dumps(report), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "network measurements"):
            reader._check_bundle_network(directory, entry.prepared, receipt)

    def test_retained_network_compares_copied_software_observations(self):
        from tests.unit.test_qemu_directed_links import QemuDirectedLinksTests
        from tests.unit.test_directed_links import _fixture, _network
        from modules.infrastructure.qemu import directed_links

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = QemuDirectedLinksTests()
            launch, deployment = fixture.launch(root)
            deployment.bindings = deployment.allocations
            fixture.transport(launch)
            seed = directed_links.apply(launch, deployment).read_bytes()
            prior = json.loads(seed)
            observed = root / "retained_network_validation.json"
            directed_links.verify_retained(launch, deployment, seed, observed)
            report = json.loads(observed.read_bytes())
            artifacts = {"retained.network_validation": {"path": observed.name}}
            receipt = {
                "artifacts": artifacts,
                "placements": [
                    {"vm_id": guest.vm_id, "guest_name": guest.name}
                    for guest in deployment.bindings
                ],
            }
            leg = {
                "network_validation": {
                    "path": "network_validation.json",
                    "size": len(seed),
                    "sha256": check_results._sha256(seed),
                }
            }
            for name, raw in (
                ("software_network_validation.json", seed),
                ("software_leg.json", json.dumps(leg).encode()),
                ("software_state.json", json.dumps({"guests": prior["bindings"]}).encode()),
            ):
                (root / name).write_bytes(raw)
                artifacts["retained.retained." + name] = {"path": name}
            prepared = SimpleNamespace(
                experiment=SimpleNamespace(
                    run=SimpleNamespace(required_prior_phase="software"),
                    provider=SimpleNamespace(config={"netperf": False}),
                    infrastructure=SimpleNamespace(
                        network=_network(), resources=_fixture(("cloud", "endpoint"))[0]
                    ),
                )
            )
            check_results._check_bundle_network(root, prepared, receipt)
            for key, changed in (
                ("prior_validation_sha256", "wrong"),
                ("retained_route_comparison", "missing"),
                ("ignored_tc_counters", []),
            ):
                observed.write_bytes(json.dumps({**report, key: changed}).encode())
                with self.subTest(key=key), self.assertRaises(ValueError):
                    check_results._check_bundle_network(root, prepared, receipt)
            observed.write_bytes(json.dumps(report).encode())
            (root / "software_network_validation.json").write_bytes(seed + b" ")
            with self.assertRaisesRegex(ValueError, "baseline"):
                check_results._check_bundle_network(root, prepared, receipt)

    def test_streams_preserve_carriage_returns_and_newlines(self):
        fixture, report = self.phase(stderr="progress\rprogress\r\n")
        entry = check_results.read_summary(fixture.root, report)[0]
        (report.parent / entry.result["stderr_artifact"]).write_bytes(b"progress\nprogress\n")
        with self.assertRaisesRegex(ValueError, "captured stderr"):
            check_results.read_summary(fixture.root, report)

    def test_canonical_metadata_stream_identity_and_cleanup_cannot_be_substituted(self):
        for changed in ("metadata", "stdout", "run_id", "lock_sha256", "receipt_sha256", "cleanup"):
            with self.subTest(changed=changed):
                fixture, report = self.phase()
                payload = json.loads(report.read_bytes())
                result = payload["results"][0]
                if changed == "metadata":
                    path = report.parent / result["metadata_artifact"]
                    metadata = json.loads(path.read_bytes())
                    metadata["case_binding"]["experiment_sha256"] = "sha256:" + "f" * 64
                    path.write_text(json.dumps(metadata), encoding="utf-8")
                elif changed == "stdout":
                    path = report.parent / result["stdout_artifact"]
                    path.write_bytes(path.read_bytes() + b"substituted\n")
                elif changed == "cleanup":
                    path = Path(result["receipt_path"])
                    receipt = json.loads(path.read_bytes())
                    receipt["temporary_resource_cleanup"] = "failed"
                    from input.configuration.runtime_receipt import canonical_json

                    path.write_bytes(canonical_json(receipt) + b"\n")
                    result["receipt_sha256"] = (
                        "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
                    )
                    report.write_text(json.dumps(payload), encoding="utf-8")
                else:
                    result[changed] = (
                        "a0000000000040008000000000000001"
                        if changed == "run_id"
                        else "sha256:" + "f" * 64
                    )
                    report.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(ValueError):
                    check_results.read_summary(fixture.root, report)

    def test_corrupt_or_missing_canonical_summary_is_an_issue(self):
        fixture, report = self.phase()
        for body in (b"{broken", b"[]", b'{"a":1,"a":1}'):
            report.write_bytes(body)
            with self.assertRaises((ValueError, TypeError)):
                check_results.read_summary(fixture.root, report)
        report.unlink()
        with self.assertRaises(ValueError):
            check_results.read_summary(fixture.root, report)

    def test_invalid_counts_and_wrong_artifact_paths(self):
        fixture, report = self.phase()
        raw = report.read_bytes()
        for field, invalid in [
            ("timestamp", "wrong"),
            ("total_tests", True),
            ("passed", 0),
            ("failed", 1),
            ("artifacts_dir", str(report.parent)),
            ("results", []),
        ]:
            data = json.loads(raw)
            data[field] = invalid
            report.write_text(json.dumps(data), encoding="utf-8")
            with self.subTest(field=field), self.assertRaises(ValueError):
                check_results.read_summary(fixture.root, report)
        data = json.loads(raw)
        row = data["results"][0]
        original = report.parent / row["stdout_artifact"]
        other = original.with_suffix(".alternate")
        original.rename(other)
        original.symlink_to(other)
        report.write_bytes(raw)
        with self.assertRaisesRegex(ValueError, "substituted stdout"):
            check_results.read_summary(fixture.root, report)

    def test_actual_retained_chain_is_immutable_and_final_transaction_is_required(self):
        from input.configuration.resolved_lock import load_lock, prepare_lock
        from input.configuration.runtime_receipt import canonical_json

        fixture = pilot_case(self)
        result_path = fixture.benchmark_continuation(producer="retained", produce_entries=True)
        entries = []
        final = result_path.parent
        software_lock = (final / "predecessor_lock.json").read_bytes()
        software = next(
            path
            for path in fixture.evidence.iterdir()
            if (path / "retained_leg.json").exists()
            and (path / "experiment_lock.json").read_bytes() == software_lock
        )
        initial_lock = (software / "predecessor_lock.json").read_bytes()
        initial = next(
            path
            for path in fixture.evidence.iterdir()
            if (path / "retained_leg.json").exists()
            and (path / "experiment_lock.json").read_bytes() == initial_lock
        )
        for path in (initial, software, final):
            experiment, _ = load_lock(path / "experiment_lock.json")
            receipt = result_path if path == final else path / "retained_leg.json"
            result = {"run_id": path.name, "receipt_sha256": check_results._sha256(
                receipt.read_bytes()
            )}
            if path != initial:
                result["predecessor_state_sha256"] = (
                    "sha256:"
                    + hashlib.sha256((path / "predecessor_state.json").read_bytes()).hexdigest()
                )
            entries.append(
                SimpleNamespace(directory=path, prepared=prepare_lock(experiment), result=result,
                                receipt=json.loads(receipt.read_bytes()))
            )
        check_results._check_canonical_retained_chain(entries)
        # The two observed software receipts must agree even if both files are replaced.
        standalone = software / "retained_leg.json"
        copied = final / "retained/software_leg.json"
        original = standalone.read_bytes()
        pin = entries[2].receipt["artifacts"]["retained.retained.software_leg.json"]
        changed = canonical_json({
            **entries[1].receipt, "temporary_resource_cleanup": "failed",
        }) + b"\n"
        for archived, current in ((changed, changed), (changed, original), (original, changed)):
            pin.update(sha256=check_results._sha256(archived), size=len(archived))
            standalone.write_bytes(current)
            copied.write_bytes(current)
            with self.assertRaisesRegex(ValueError, "software observation"):
                check_results._check_canonical_retained_chain(entries)
        standalone.write_bytes(original)
        copied.write_bytes(original)
        # Re-read all three locks even when their plans were already checked.
        path = final / "experiment_lock.json"
        original = path.read_bytes()
        path.write_bytes(software_lock)
        with self.assertRaises(ValueError):
            check_results._check_canonical_retained_chain(entries)
        path.write_bytes(original)

        for filename, key, wrong in (
            ("software_attempt", "schema_version", True),
            ("software_attempt_completed", "state_sha256", "sha256:" + "0" * 64),
            ("benchmark_attempt", "attempt_id", "invalid"),
            ("benchmark_attempt_completed", "schema_version", 1.0),
            ("benchmark_attempt_completed", "state_sha256", "invalid"),
        ):
            with self.subTest(filename=filename, key=key):
                path = final / "retained" / (filename + ".json")
                original = path.read_bytes()
                changed = {**json.loads(original), key: wrong}
                path.write_bytes(canonical_json(changed) + b"\n")
                with self.assertRaises(ValueError):
                    check_results._check_canonical_retained_chain(entries)
                path.write_bytes(original)
        check_results._check_canonical_retained_chain(entries)
        predecessor = software / "predecessor_lock.json"
        predecessor.write_bytes(software_lock)
        with self.assertRaisesRegex(ValueError, "preceding immutable leg"):
            check_results._check_canonical_retained_chain(entries)
        predecessor.write_bytes(initial_lock)
        transaction = final / "retained/transaction.json"
        raw = transaction.read_bytes()
        record = json.loads(raw)
        record["deployment_teardown"] = "failed"
        transaction.write_bytes(canonical_json(record) + b"\n")
        with self.assertRaisesRegex(ValueError, "guarded teardown"):
            check_results._check_canonical_retained_chain(entries)
        transaction.write_bytes(raw)
        (final / "predecessor_state.json").write_bytes(b"{}\n")
        with self.assertRaisesRegex(ValueError, "preceding immutable leg"):
            check_results._check_canonical_retained_chain(entries)

    def test_strict_r03_uses_actual_analyzer_and_rejects_held_and_nonfinite_offsets(self):
        import csv
        from modules.benchmarks.empty import analysis
        from tests.unit.empty_clock_fixtures import correlated_fixture, save_proof

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, _proof, _records = correlated_fixture(root)
            (root / "manifest.json").write_bytes(analysis.encode(manifest))
            annotated = analysis.analyze(manifest, root)
            self.assertTrue(annotated["analysis_complete"], annotated["holds"])
            annotated["native_collection_holds"] = []
            (root / "annotated.json").write_bytes(analysis.encode(annotated))
            collection = root / "collection.json"
            complete = analysis.encode({"complete": True, "errors": []})
            collection.write_bytes(complete)
            output = io.StringIO(newline="")
            writer = csv.writer(output)
            writer.writerow([item["column"] for item in annotated["timings"]])
            values = [item["offset_seconds"] for item in annotated["timings"]]
            writer.writerow(values)
            (root / "timings.csv").write_text(output.getvalue())
            receipt = {
                "artifacts": {
                    name: {"path": name}
                    for name in (
                        "manifest.json",
                        "annotated.json",
                        "timings.csv",
                        "collection.json",
                    )
                }
            }
            check_results._check_canonical_trace(root, receipt)
            for partial in (
                {"complete": False, "errors": []},
                {"complete": 1, "errors": []},
                {"complete": True, "errors": ["missing scheduler stream"]},
            ):
                collection.write_bytes(analysis.encode(partial))
                with self.subTest(collection=partial), self.assertRaisesRegex(
                    ValueError, "native collection is incomplete or held"
                ):
                    check_results._check_canonical_trace(root, receipt)
            collection.write_bytes(complete)
            forged = {**annotated, "native_collection_holds": ["unexpected hold"]}
            (root / "annotated.json").write_bytes(analysis.encode(forged))
            with self.assertRaisesRegex(ValueError, "trace analysis remains incomplete or held"):
                check_results._check_canonical_trace(root, receipt)
            (root / "annotated.json").write_bytes(analysis.encode(annotated))
            for missing in ("", "nan", "inf"):
                output = io.StringIO(newline="")
                writer = csv.writer(output)
                writer.writerow([item["column"] for item in annotated["timings"]])
                writer.writerow([missing, *values[1:]])
                (root / "timings.csv").write_text(output.getvalue())
                with self.subTest(value=missing), self.assertRaises(ValueError):
                    check_results._check_canonical_trace(root, receipt)
            proof = json.loads((root / manifest["proof"]["path"]).read_bytes())
            proof["clocks"] = {}

            save_proof(root, manifest, proof)
            (root / "manifest.json").write_bytes(analysis.encode(manifest))
            with self.assertRaisesRegex(ValueError, "incomplete or held"):
                check_results._check_canonical_trace(root, receipt)

    def test_finalized_replay_reproves_bounded_embedded_native_inputs(self):
        import base64
        import copy
        import gzip
        from infrastructure import replay, replay_evidence
        from tests.unit.test_replay_lifecycle import spec
        from tests.unit.test_replay_evidence import fixture

        raw, observation, exchanges, management, before, after = fixture()
        specification = {**spec(), "validation": True}
        specification["targets"] = specification["targets"][:1]
        context = replay.Replay(specification)

        def snapshot(value, count, size):
            text = "".join(
                f"[{count}:{size}] -A FORWARD -s {source}/32 -d {target}/32 "
                f"-i {incoming} -o {outgoing} -m comment --comment {context.comment} -j ACCEPT\n"
                for source, target, incoming, outgoing in (
                    ("10.0.0.2", "172.20.1.10", "tun7", "enp7s0"),
                    ("172.20.1.10", "10.0.0.2", "enp7s0", "tun7"),
                )
            )
            return {key: item for key, item in value.items() if key != "counters"} | {"raw": text}

        native = {key: observation[key] for key in ("physical_interface", "queue_framing")}
        native.update(
            tun="tun7",
            before=snapshot(observation["before"], 0, 0),
            after=snapshot(observation["after"], 2, 219),
        )
        raw["observation.json"] = json.dumps(native).encode()
        raw.update(
            {
                name: (
                    b"4 packets captured\n4 packets received by filter\n"
                    b"0 packets dropped by kernel\n"
                )
                for name in ("physical.stderr", "tun.stderr")
            }
        )
        entry = {
            "vm_id": 1,
            "cleanup": "verified",
            "specification": specification,
            "proof_start": snapshot(observation["proof_start"], 0, 0),
            "proof_end": snapshot(observation["proof_end"], 2, 219),
            "guard_before": snapshot(before, 2, 219),
            "guard_after": snapshot(after, 2, 219),
            "exchanges": exchanges,
            "management": management,
            "observer_ready": {
                "ready": True,
                "invocation_id": context.invocation_id,
                "spec_sha256": context.digest,
                "lease_seconds": 60,
            },
            "observer_final": {
                "status": "ok",
                "result": {"stopped": True, "spec_sha256": context.digest},
            },
            "raw_files": {
                name: {
                    "bytes": len(body),
                    "sha256": hashlib.sha256(body).hexdigest(),
                    "gzip_base64": base64.b64encode(gzip.compress(body)).decode(),
                }
                for name, body in raw.items()
            },
            "proof": replay_evidence.prove(raw, observation, exchanges, management, before, after),
        }
        ordinary = {key: value for key, value in specification.items() if key != "validation"}
        ordinary["invocation_id"] = str(uuid4())
        report = {
            "status": "complete",
            "cleanup": "verified",
            "endpoints": [{"vm_id": 1, "cleanup": "verified", "specification": ordinary}],
            "finite_validation": [entry],
        }
        reader = check_results
        reader._check_canonical_replay(report, required=True)
        # Historical output remains exact; only an explicitly selected current policy
        # invokes the new scope, and that scope is reconstructed from the same spec.
        historical = copy.deepcopy(entry["proof"])
        current = copy.deepcopy(report)
        current["finite_validation"][0]["proof"] = replay_evidence.prove(
            raw,
            {**observation, "endpoint_network": str(context.address.network)},
            exchanges,
            management,
            before,
            after,
            targets=tuple(context.targets),
        )
        reader._check_canonical_replay(current, required=True)
        for scope in (
            None,
            {"policy": "other", "targets": sorted(context.targets)},
            {"policy": "selected-routes-v1", "targets": ["172.20.1.11"]},
        ):
            changed = copy.deepcopy(current)
            changed["finite_validation"][0]["proof"]["physical_scope"] = scope
            with self.subTest(scope=scope), self.assertRaises(ValueError):
                reader._check_canonical_replay(changed, required=True)
        changed = copy.deepcopy(current)
        del changed["finite_validation"][0]["proof"]["physical_scope"]
        with self.assertRaises(ValueError):
            reader._check_canonical_replay(changed, required=True)
        self.assertEqual(
            replay_evidence.prove(raw, observation, exchanges, management, before, after),
            historical,
        )
        for change in ("missing", "corrupt", "proof", "cleanup", "attach"):
            changed = copy.deepcopy(report)
            row = changed["finite_validation"][0]
            if change == "missing":
                del row["raw_files"]["uplink.log"]
            elif change == "corrupt":
                row["raw_files"]["uplink.log"]["sha256"] = "f" * 64
            elif change == "proof":
                row["proof"]["icmp_packets"] = 99
            elif change == "attach":
                row["observer_ready"]["ready"] = False
            else:
                row["cleanup"] = "failed"
            with self.subTest(change=change), self.assertRaises(ValueError):
                reader._check_canonical_replay(changed, required=True)
        del report["finite_validation"]
        reader._check_canonical_replay(report, required=False)
        with self.assertRaises(ValueError):
            reader._check_canonical_replay(report, required=True)

    def test_canonical_portable_classification_rejects_two_native_records_for_thirty(self):
        self._classification_records(historical=False)

    def test_genuine_v2_classification_remains_readable_with_exact_historical_binding(self):
        self._classification_records(historical=True)

    def test_classification_requires_the_images_in_the_lock(self):
        changes = {
            "port": ("staged_ref", lambda ref: ref.replace(":15300/", ":15301/")),
            "repository": ("staged_ref", lambda ref: ref.replace("/image-classification-", "/")),
            "source": ("source_ref", lambda ref: ref.replace("/private/", "/other/")),
            "config": ("config_digest", lambda _: "sha256:" + "f" * 64),
            "subscriber": ("vm_id", lambda _: 1),
        }
        for name, substitute in changes.items():
            with self.subTest(mismatch=name):
                self._classification_records(historical=False, substitute=substitute)

    def test_classification_uses_the_locked_shared_registry_repository(self):
        self._classification_records(historical=False, shared=True)
        self._classification_records(
            historical=False, shared=True,
            substitute=("staged_ref", lambda ref: ref.replace("/continuum/test/workloads/", "/")),
        )

    def _classification_records(self, *, historical, shared=False, substitute=None):
        # pylint: disable=too-many-locals
        import yaml
        from input.configuration.resolve_experiment import resolve_experiment
        from input.configuration.resolved_lock import prepare_lock
        from input.configuration.runtime_receipt import write_private_receipt
        from modules.benchmarks.result_bundle import load_result_bundle, write_result_bundle
        from modules.benchmarks.image_classification.measurements import extract
        from modules.benchmarks.image_classification.runtime import _publisher_metrics
        from tests.unit.workload_fixtures import pilot_pin_fixture
        from tests.unit.test_classification_measurements import component, worker
        from tests.unit.test_scoped_image_classification import _publisher_logs
        from tests.unit.test_benchmark_result_bundle import _result

        reader = check_results
        source_root = Path(__file__).resolve().parents[2]
        for raw_count in ((30,) if shared or substitute else (30, 2)):
            with self.subTest(raw_count=raw_count), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                selection = root / e2e_utils.OPERATIONAL_CASES["benchmark_k8s_resume"][-1]
                selection.parent.mkdir(parents=True)
                document = yaml.safe_load(
                    (
                        source_root / e2e_utils.OPERATIONAL_CASES["benchmark_k8s_resume"][-1]
                    ).read_bytes()
                )
                document["run"]["targets"] = ["infrastructure", "software", "benchmark"]
                software = yaml.safe_load(
                    (
                        source_root / "configs/profiles/software/k8s-endpoint-runtime.yaml"
                    ).read_bytes()
                )
                software["software"]["modules"][0]["config"]["image_pins"] = pilot_pin_fixture()[0]
                (root / "software.yaml").write_text(yaml.safe_dump(software))
                (root / "environment.yaml").write_text(
                    yaml.safe_dump(
                        {
                            "schema_version": 1,
                            "kind": "ContinuumEnvironment",
                            "provider": {
                                "name": "qemu",
                                "config": {
                                    "base_path": str(root / "runtime"),
                                    "delete_on_exit": True,
                                },
                            },
                        }
                    )
                )
                document["use"] = {
                    "software": str(root / "software.yaml"),
                    "environment": str(root / "environment.yaml"),
                }
                self.enterContext(mock.patch.dict(
                    e2e_utils.OPERATIONAL_CASES, fixture=(str(selection),)
                ))
                if historical:
                    del document["benchmark"]["config"]["image_pins"]
                selection.write_text(yaml.safe_dump(document))
                port = 5000 if historical else 15300
                if not historical:
                    operator_env = root / "operator-environment.yaml"
                    environment = yaml.safe_load((root / "environment.yaml").read_bytes())
                    environment["provider"]["config"]["registry_port"] = port
                    if shared:
                        environment["provider"]["config"]["registry_namespace"] = "continuum/test"
                        (root / "environment.yaml").write_text(yaml.safe_dump(environment))
                    operator_env.write_text(yaml.safe_dump(environment))
                    document["use"]["environment"] = str(operator_env)
                    for role, pin in document["benchmark"]["config"]["image_pins"].items():
                        digest = pin["source_ref"].partition("@")[2]
                        pin["source_ref"] = f"oci-archive:/private/{role}.tar@{digest}"
                else:
                    document["benchmark"]["config"]["image_pins"] = {
                        role: {
                            "source_ref": "oci-archive:/private/" + role + ".tar@sha256:" + leaf,
                            "config_digest": "sha256:" + config,
                        }
                        for role, leaf, config in (
                            (
                                "publisher",
                                "554ba1575dca03269db21dd9fceaff82ec33a590e4f2e3f6977773bb0cf44312",
                                "c3cd6df128cb39a3b1e0037b2e4084bfc05bb52b10de9f52e1f0ea07811d4d7f",
                            ),
                            (
                                "subscriber",
                                "144b42bc19b0a33b0b4718e901b9ea59bde451f65a9b43d05d1da94cea1e0d62",
                                "683376a55bf0f91731e17e12f99775b257bf4ec290548395c7339714a25f8359",
                            ),
                        )
                    }
                private = root / "operator.yaml"
                private.write_text(yaml.safe_dump(document))
                prepared = prepare_lock(resolve_experiment(private))
                directory = root / uuid4().hex
                directory.mkdir(mode=0o700)
                (directory / "benchmark").mkdir()
                write_private_receipt(
                    directory / "experiment_lock.json", prepared.serialized, "lock"
                )
                lines = [
                    line
                    for line in _publisher_logs()
                    if "Finished," not in line and "images have" not in line
                ]
                lines = lines * (raw_count // 2) + [
                    f"2026-11-07T00:00:00.000007Z Finished, sent {raw_count} images",
                    f"2026-11-07T00:00:00.000008Z All {raw_count} images have been received back",
                ]
                components = [
                    component("subscriber", worker((100,) * raw_count), cri=True),
                    component("publisher", ("\n".join(lines) + "\n").encode(), vm_id=3),
                ]
                prefix = "continuum/test/workloads/" if shared else ""
                for item in components:
                    pin = document["benchmark"]["config"]["image_pins"][item["role"]]
                    leaf = pin["source_ref"].partition("@")[2]
                    item["image"].update(
                        source_ref=pin["source_ref"],
                        manifest_digest=leaf,
                        config_digest=pin["config_digest"],
                        observed_image_id=pin["config_digest"],
                        staged_ref=(f"127.0.0.1:{port}/{prefix}"
                                    f"image-classification-{item['role']}@{leaf}"),
                    )
                if substitute:
                    # Recompute the native samples, placements, receipt and all hashes together.
                    field, change = substitute
                    image = components[0]["image"]
                    image[field] = change(image[field])
                    image["observed_image_id"] = image["config_digest"]
                    components[0]["vm_id"] = image["vm_id"]
                samples, measurement, _ = extract(
                    components,
                    {"subscriber": 30, "publisher.3": 30},
                    configured_demand={
                        "frequency_hz_per_publisher": 1,
                        "duration_seconds": 30,
                        "publisher_count": 1,
                        "kind": "configured_nominal_demand_not_observed_offer_rate",
                    },
                )
                paths = {
                    "experiment.lock": "experiment_lock.json",
                    "samples.csv": "benchmark/samples.csv",
                    "measurement.json": "benchmark/measurement.json",
                }
                (directory / paths["samples.csv"]).write_bytes(samples)
                (directory / paths["measurement.json"]).write_text(
                    json.dumps(measurement, sort_keys=True)
                )
                for item in components:
                    (directory / item["artifact"]).write_bytes(item["raw"])
                    paths[item["role"] + ".native"] = item["artifact"]
                result = _result()
                result.update(
                    run_id=str(UUID(hex=directory.name)),
                    procedure_id="image_classification",
                    lock_sha256="sha256:" + hashlib.sha256(prepared.serialized).hexdigest(),
                    observed_images=[item["image"] for item in components],
                    placements=[
                        {
                            "role": item["role"],
                            "vm_id": item["vm_id"],
                            "guest_name": f'guest{item["vm_id"]}',
                            "runtime_node": f'node{item["vm_id"]}',
                        }
                        for item in components
                    ],
                    metrics={
                        "publisher.3.latency_avg": _publisher_metrics(lines, raw_count)[1][
                            "latency_avg"
                        ]
                    },
                )
                receipt = write_result_bundle(
                    directory,
                    result=result,
                    expected_artifact_roles=tuple(paths),
                    artifact_paths=paths,
                )
                binding, _ = e2e_utils.resolve_canonical_case(
                    str(selection),
                    {"experiments": {str(selection): {"experiment": str(private)}}},
                    historical=historical,
                )
                if historical:
                    binding["admission"] = "/historical/admission.json"
                    with self.assertRaisesRegex(ValueError, "historical"):
                        e2e_utils.resolve_canonical_case(
                            str(selection),
                            {"experiments": {str(selection): {"experiment": str(private)}}},
                            historical=True, for_launch=True,
                        )
                test_config = root / "scripts/test/test_config.json"
                test_config.parent.mkdir(parents=True)
                test_config.write_bytes((source_root / reader.TEST_CONFIG_PATH).read_bytes())
                row = {
                    "execution_contract": "canonical-v2" if historical else "canonical-v3",
                    "run_id": directory.name,
                    "lock_sha256": result["lock_sha256"],
                    "invocation_directory": str(directory),
                    "receipt_path": str(receipt),
                    "receipt_sha256": "sha256:" + hashlib.sha256(receipt.read_bytes()).hexdigest(),
                    "case_binding": binding,
                    "config_path": str(selection),
                    "success": True,
                    "exit_code": 0,
                    "timed_out": False,
                    "stdout": str(receipt) + "\n",
                    "stderr": "",
                }
                if substitute:
                    self.assertTrue(load_result_bundle(directory)["acceptance"]["passed"])
                    context = {
                        "prepared": prepared, "evidence_root": root,
                        "run_id": directory.name, "lock_sha256": result["lock_sha256"],
                    }
                    success, reason, _ = e2e_utils.detect_canonical_success(
                        row["stdout"], "", 0, context
                    )
                    with self.subTest(check="launch"):
                        self.assertFalse(success, reason)
                        self.assertIn("image", reason)
                    with self.subTest(check="replay"), self.assertRaisesRegex(ValueError, "image"):
                        reader._read_canonical_result(root, row)
                elif raw_count == 30:
                    row.update(
                        execution_time=0.1, start_time="offline",
                        parameter_overrides={}, base_images_rebuilt=[],
                        success_reason=("Success: canonical invocation receipt "
                                        "and exact lock verified"),
                    )
                    report = Path(e2e_utils.save_test_results([row], str(root)))
                    if historical:
                        _legacy(report)
                    observed = reader.read_summary(root, report)[0]
                    self.assertEqual(
                        observed.result["execution_contract"], row["execution_contract"]
                    )
                    if historical:
                        for key in ("receipt_sha256", "lock_sha256"):
                            original = row[key]
                            row[key] = "sha256:" + "f" * 64
                            with self.subTest(key=key), self.assertRaises(ValueError):
                                reader._read_canonical_result(root, row)
                            row[key] = original
                    elif not shared:
                        environment["provider"]["config"]["registry_port"] = 15301
                        operator_env.write_text(yaml.safe_dump(environment))
                        with self.assertRaisesRegex(ValueError, "complete composed prepared lock"):
                            reader.read_summary(root, report)
                else:
                    with self.assertRaisesRegex(ValueError, "configured raw count"):
                        reader._read_canonical_result(root, row)


class OperationalPassTests(unittest.TestCase):
    """Use production summary serialization. Native receipt and chain fixtures are above."""

    def setUp(self):
        # unittest exits the temporary directory after the last patch.
        # pylint: disable-next=consider-using-with
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.revision = "a" * 40
        self.bases = [self.root / "pass one", self.root / "pass two"]
        self.reports = []
        self.report = self.root / static_audit.REPORTS / "cloud_static_audit_extended_100.json"
        self.report.parent.mkdir(parents=True)
        self.audit = {
            "python": static_audit.PYTHON[0],
            "started_ns": 100,
            "finished_ns": 200,
            "checkout": str(self.root),
            "revision": self.revision,
            "final_revision": self.revision,
            "required": {
                key: {"exit": 0, "command": cmd} for key, cmd in static_audit.REQUIRED.items()
            },
            "informational": {
                key: {"exit": 1, "command": cmd} for key, cmd in static_audit.LINT.items()
            },
        }
        self.report.write_text(json.dumps(self.audit))
        self.revision_check = self.enterContext(
            mock.patch.object(static_audit, "clean_revision", return_value=self.revision)
        )
        self.enterContext(
            mock.patch.object(check_results, "_read_canonical_result", side_effect=self.validated)
        )
        self.chain = self.enterContext(
            mock.patch.object(check_results, "_check_canonical_retained_chain")
        )
        start = 201
        for base in self.bases:
            pass_id = str(uuid4())
            for scenario, cases in e2e_utils.OPERATIONAL_CASES.items():
                rows = []
                workspace = base / scenario
                for index, case in enumerate(cases):
                    run_id = uuid4().hex
                    rows.append(
                        {
                            "config_path": case,
                            "run_id": run_id,
                            "execution_contract": "canonical-v3",
                            "invocation_directory": str(base / (scenario + "-results") / run_id),
                            "operational": {
                                "checkout": str(self.root),
                                "audit_sha256": self.audit_digest(),
                                "revision": self.revision,
                                "final_revision": self.revision,
                                "pass_id": pass_id,
                                "started_ns": start,
                                "finished_ns": start + 1,
                            },
                            "success": True,
                            "execution_time": 1,
                            "start_time": "2026-11-17 04:00:00",
                            "base_images_rebuilt": [],
                            "parameter_overrides": {},
                            "base": str(workspace),
                            "delete": index == len(cases) - 1,
                        }
                    )
                    start += 2
                self.reports.append(
                    Path(
                        e2e_utils.save_test_results(
                            rows, str(workspace / ".continuum/test_results")
                        )
                    )
                )

    @staticmethod
    def validated(root, row):
        experiment = SimpleNamespace(
            provider=SimpleNamespace(
                config={"base_path": row["base"], "delete_on_exit": row["delete"]}
            ),
            infrastructure=SimpleNamespace(network=SimpleNamespace(emulation=False)),
        )
        return SimpleNamespace(
            result=row,
            selection=root / row["config_path"],
            directory=Path(row["invocation_directory"]),
            prepared=SimpleNamespace(experiment=experiment),
        )

    def audit_digest(self):
        return "sha256:" + hashlib.sha256(self.report.read_bytes()).hexdigest()

    def bind_summaries(self):
        for report in self.reports:
            data = json.loads(report.read_bytes())
            for row in data["results"]:
                row["operational"]["audit_sha256"] = self.audit_digest()
                _metadata(row, report)
            report.write_text(json.dumps(data), encoding="utf-8")

    def verify(self):
        check_results.check_candidate(self.root, self.report, self.bases)

    def _standalone(self, order):
        rows = json.loads(self.reports[-1].read_bytes())["results"]
        for row in rows:
            del row["operational"], row["metadata_artifact"]
        selected = [rows[i] for i in order]
        return Path(e2e_utils.save_test_results(selected, str(self.root / str(order))))

    def test_standalone_benchmark_replays_the_same_complete_chain(self):
        report = self._standalone((0, 1, 2))
        entries = check_results.read_summary(self.root, report)
        self.chain.assert_called_once_with(entries)
        self.chain.side_effect = ValueError("unrelated predecessor")
        with self.assertRaisesRegex(ValueError, "unrelated predecessor"):
            check_results.read_summary(self.root, report)
        _legacy(report)
        with self.assertRaisesRegex(ValueError, "unrelated predecessor"):
            check_results.read_summary(self.root, report)

    def test_standalone_benchmark_triples_require_order_and_unique_legs(self):
        for order in ((1, 0, 2), (0, 2, 2)):
            with self.subTest(order=order), self.assertRaisesRegex(ValueError, "benchmark"):
                check_results.read_summary(self.root, self._standalone(order))
        self.chain.assert_not_called()

    def test_single_and_partial_summaries_only_replay_the_included_results(self):
        for order in ((0,), (2,), (0, 1)):
            entries = check_results.read_summary(self.root, self._standalone(order))
            self.assertEqual(len(entries), len(order))
        self.chain.assert_not_called()

    def test_requires_two_complete_passes_and_current_clean_source(self):
        self.verify()
        self.assertEqual(self.chain.call_count, 2)
        for bases in ([], self.bases[:1], self.bases[:1] * 2, self.bases[::-1]):
            with self.subTest(bases=bases), self.assertRaises(ValueError):
                check_results.check_candidate(self.root, self.report, bases)
        for revision in (None, "b" * 40):
            self.revision_check.return_value = revision
            with self.assertRaises(ValueError):
                self.verify()
        self.revision_check.side_effect = [self.revision, None]
        with self.assertRaises(ValueError):
            self.verify()

    def test_absent_ambiguous_and_redirected_results(self):
        last = self.reports[-1]
        duplicate = last.with_name("test_results_extra.json")
        duplicate.write_bytes(last.read_bytes())
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.verify()
        duplicate.unlink()
        last.rename(duplicate.with_suffix(".backup"))
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.verify()
        last.symlink_to(duplicate.with_suffix(".backup"))
        with self.assertRaisesRegex(ValueError, "canonical"):
            self.verify()

    def test_match_commands_to_the_recorded_audit_interpreter(self):
        self.audit["python"] = "/another/venv/bin/python3"
        for group in ("required", "informational"):
            for check in self.audit[group].values():
                command = check["command"]
                if command[0] == static_audit.PYTHON[0]:
                    check["command"] = [self.audit["python"], *command[1:]]
        self.report.write_bytes(json.dumps(self.audit).encode())
        self.bind_summaries()
        self.verify()
        for group, name in (("required", "tests"), ("informational", "ansible")):
            command = self.audit[group][name]["command"]
            self.audit[group][name]["command"] = [static_audit.PYTHON[0], *command[1:]]
            self.report.write_bytes(json.dumps(self.audit).encode())
            with self.subTest(group=group), self.assertRaisesRegex(
                ValueError, "inconsistent static check"
            ):
                self.verify()
            self.audit[group][name]["command"] = command

    def test_stale_failed_or_incomplete_audit(self):
        required = self.audit["required"]
        missing = {key: check for key, check in required.items() if key != "docs"}
        extra = {**required, "extra": required["docs"]}
        failed_tests = {**required, "tests": {**required["tests"], "exit": 1}}
        failed_docs = {**required, "docs": {**required["docs"], "exit": 1}}
        incomplete = "complete --extended audit"
        for field, value, reason in (
            ("revision", None, "revision mismatch"),
            ("final_revision", "b" * 40, "revision mismatch"),
            ("checkout", "/other", "checkout or revision mismatch"),
            ("started_ns", 99, "report name mismatch"),
            ("finished_ns", 203, "overlaps or predates"),
            ("required", {}, incomplete),
            ("required", missing, incomplete),
            ("required", extra, incomplete),
            ("required", failed_tests, "failed static check: tests"),
            ("required", failed_docs, "failed static check: docs"),
            ("informational", {}, incomplete),
        ):
            self.report.write_text(json.dumps({**self.audit, field: value}))
            self.bind_summaries()
            with self.subTest(field=field, reason=reason), self.assertRaisesRegex(
                ValueError, reason
            ):
                self.verify()
        self.report.write_text(json.dumps(self.audit))
        self.bind_summaries()
        self.report.with_name("cloud_static_audit_extended_101.json").write_text("{")
        with self.assertRaisesRegex(ValueError, "latest"):
            self.verify()

    def test_later_routine_audit_does_not_replace_an_extended_report(self):
        routine = self.report.with_name("cloud_static_audit_400.json")
        routine.write_text("{", encoding="utf-8")
        self.verify()
        routine.write_text(json.dumps({**self.audit, "informational": {}}), encoding="utf-8")
        self.verify()
        with self.assertRaisesRegex(ValueError, "latest"):
            check_results.check_candidate(self.root, routine, self.bases)

    def test_audit_bytes_are_bound_at_execution_and_rechecked_after_verification(self):
        raw = self.report.read_bytes()
        self.report.write_bytes(raw + b"\n")
        with self.assertRaisesRegex(ValueError, "digest"):
            self.verify()
        self.report.write_bytes(raw)
        self.chain.side_effect = lambda _entries: self.report.write_bytes(raw + b" ")
        with self.assertRaisesRegex(ValueError, "changed during"):
            self.verify()

    def test_new_audit_reserved_during_the_closing_source_check_blocks_acceptance(self):
        def revision(_root):
            if self.revision_check.call_count == 2:
                self.report.with_name("cloud_static_audit_extended_400.json").touch()
            return self.revision

        self.revision_check.side_effect = revision
        with self.assertRaisesRegex(ValueError, "changed during"):
            self.verify()

    def test_each_of_twelve_executions_requires_the_same_audit_digest(self):
        for report in self.reports:
            original = report.read_bytes()
            data = json.loads(original)
            for index, row in enumerate(data["results"]):
                with self.subTest(report=report.name, index=index), self.assertRaisesRegex(
                    ValueError, "digest"
                ):
                    del row["operational"]["audit_sha256"]
                    _metadata(row, report)
                    report.write_text(json.dumps(data), encoding="utf-8")
                    self.verify()
                row["operational"]["audit_sha256"] = self.audit_digest()
                _metadata(row, report)
                report.write_bytes(original)

    def test_candidate_rejects_unversioned_summaries_even_with_current_contract(self):
        _legacy(self.reports[0])
        with self.assertRaisesRegex(ValueError, "current runner summary"):
            self.verify()

    def test_wrong_source_order_member_or_teardown_even_with_matching_metadata(self):
        first = json.loads(self.reports[0].read_bytes())["results"][0]
        last = self.reports[-1]
        raw = last.read_bytes()
        for field, value in (
            ("revision", None),
            ("final_revision", "b" * 40),
            ("checkout", "/other"),
            ("pass_id", first["operational"]["pass_id"]),
            ("started_ns", 101),
            ("finished_ns", 2**80),
            ("config_path", first["config_path"]),
            ("run_id", first["run_id"]),
            ("execution_contract", "canonical-v2"),
            ("base", "/other"),
            ("invocation_directory", "/other"),
            ("delete", True),
        ):
            data = json.loads(raw)
            row = data["results"][0]
            target = row if field in row else row["operational"]
            target[field] = value
            last.write_text(json.dumps(data), encoding="utf-8")
            _metadata(row, last)
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.verify()

    def test_cli_requires_explicit_input_and_reports_failures(self):
        with mock.patch.object(check_results.sys, "argv", ["audit"]), self.assertRaises(SystemExit):
            check_results.main()
        with mock.patch.object(
            check_results.sys,
            "argv",
            ["audit", "--candidate", str(self.report), *map(str, self.bases)],
        ), mock.patch.object(check_results, "ROOT", self.root):
            self.assertEqual(check_results.main(), 0)
            self.reports[0].unlink()
            self.assertEqual(check_results.main(), 1)
