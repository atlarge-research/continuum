"""Offline routing checks for the staged normal Continuum CLI."""

from contextlib import redirect_stdout
from dataclasses import replace
import json
import hashlib
import io
import os
from pathlib import Path
import tempfile
import subprocess
import sys
import unittest
from unittest.mock import patch

import yaml

import continuum
from input import input as legacy_input
from tests.unit.pilot_fixtures import pilot_case
from modules.infrastructure.qemu import runtime
from modules.pilot_execution import RetainedLegCompletion, RetainedLegFailure
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import canonical_json


class PilotCLITests(unittest.TestCase):
    def test_plan_inspects_the_template_without_execution(self):
        """Show selected targets and resources, including the per-vCPU quota."""
        source = Path(__file__).resolve().parents[2] / "configs/experiments/template.yaml"
        output = io.StringIO()
        with (patch.dict(os.environ, {}, clear=True), redirect_stdout(output),
              patch.object(continuum, "_run_canonical") as run):
            self.assertEqual(continuum.cli(["--plan", str(source)]), 0)
            with tempfile.TemporaryDirectory() as work, self.assertLogs(level="ERROR"):
                invalid = Path(work) / "invalid.yaml"
                invalid.write_text("invalid: [")
                self.assertEqual(continuum.cli(["--plan", str(invalid)]), 1)
            run.assert_not_called()
            prepared = prepare_lock(resolve_experiment(source))
        self.assertEqual(output.getvalue().splitlines(), [
            "Planned phases infrastructure software",
            "VM Cluster vCPUs GiB Quota",
            "1 'cloud-1' 4 16.0 1.0",
            "2 'endpoint-1' 1 2.0 0.5",
            "Resume fingerprint " + prepared.resume_fingerprint,
        ])

    def test_plan_keeps_each_cluster_on_one_line(self):
        """Escape control characters in user-supplied names."""
        source = pilot_case(self).fresh_case()
        document = yaml.safe_load(source.read_text())
        document["infrastructure"]["clusters"][0]["id"] = "cloud\nrow\x1b[2J"
        source.write_text(yaml.safe_dump(document))
        with patch.dict(os.environ, {}, clear=True), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(continuum.cli(["--plan", str(source)]), 0)
        self.assertEqual(output.getvalue().splitlines()[2], r"1 'cloud\nrow\x1b[2J' 2 2.0 1.0")

    def test_plan_rejects_launch_options_and_runner_handoffs(self):
        """A planning invocation cannot be mistaken for an execution."""
        handoff = {
            "CONTINUUM_PILOT_RUN_ID": "a0000000000040008000000000000001",
            "CONTINUUM_PILOT_EXPECTED_LOCK_SHA256": "sha256:" + "a" * 64,
        }
        for options, environment in ((["--plan", "--output-dir", "out"], {}),
                                     (["--plan"], handoff), (["--pla"], {})):
            with (self.subTest(options=options), patch.dict(os.environ, environment, clear=True),
                  patch.object(continuum, "_run_canonical") as run,
                  patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as exc):
                continuum.cli([*options, "experiment.yaml"])
            self.assertEqual(exc.exception.code, 2)
            run.assert_not_called()

    def test_fresh_process_canonical_failure_does_not_import_compatibility_runtime(self):
        """Exercise real coordinator imports without an earlier test warming sys.modules."""
        script = """
import sys
import continuum
assert continuum.cli([sys.argv[1]]) == 1
retired = {
    'input.input', 'input.configuration.yaml_parser',
    'input.configuration.legacy_projection', 'resource_manager.plans',
    'resource_manager.resource_manager',
}
assert not retired.intersection(sys.modules), retired.intersection(sys.modules)
"""
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "retired.yaml"
            source.write_text("schema_version: 1\nkind: ContinuumExperiment\ndomains: {}\n")
            with patch.dict(os.environ, {}, clear=True):
                completed = subprocess.run(
                    [sys.executable, "-c", script, str(source)],
                    cwd=Path(__file__).resolve().parents[2],
                    text=True, capture_output=True, check=False, timeout=30,
                )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("domains", completed.stderr)

    def test_ini_sections_cannot_trigger_invocation_or_fallback(self):
        """Historical configurations are data, even when renamed to YAML."""
        with tempfile.TemporaryDirectory() as directory:
            for name in ("local.cfg", "local.yaml"):
                source = Path(directory) / name
                source.write_text("[infrastructure]\nprovider = qemu\n"
                                  "[benchmark]\nresource_manager = mist\n"
                                  "[execution_model]\nmodel = openfaas\n", encoding="utf-8")
                with (
                    self.subTest(name=name),
                    patch.dict(os.environ, {}, clear=True),
                    patch("modules.pilot_execution.prepare_invocation") as prepare,
                    patch.object(legacy_input, "start") as legacy,
                    self.assertLogs(level="ERROR") as logs,
                ):
                    self.assertEqual(continuum.cli([str(source)]), 1)
                    self.assertIn("invalid YAML", logs.output[0])
                    prepare.assert_not_called()
                    legacy.assert_not_called()

    def test_canonical_cli_refuses_retired_run_flags_before_invocation(self):

        fixture = pilot_case(self)
        source = fixture.fresh_case(software=False, delete=False)
        original = yaml.safe_load(source.read_text())
        for key in ("dry_run", "clean"):
            for value in (False, True):
                with self.subTest(key=key, value=value):
                    document = dict(original, run=dict(original["run"], **{key: value}))
                    source.write_text(yaml.safe_dump(document))
                    with (
                        patch.dict(os.environ, {}, clear=True),
                        patch("modules.pilot_execution.prepare_invocation") as prepare,
                        patch.object(legacy_input, "start") as legacy,
                        self.assertLogs(level="ERROR") as logs,
                    ):
                        self.assertEqual(continuum.cli([str(source)]), 1)
                    self.assertIn(key, logs.output[0])
                    prepare.assert_not_called()
                    legacy.assert_not_called()

    def test_runner_handoff_rejects_unpaired_or_nonadmitted_fields_before_legacy_parse(self):
        """Private handoff scalars cannot select the legacy executor or stand alone."""
        fields = {'CONTINUUM_PILOT_RUN_ID': 'a0000000000040008000000000000001',
                  'CONTINUUM_PILOT_EXPECTED_LOCK_SHA256': 'sha256:'+'a'*64}
        for environment in ({'CONTINUUM_PILOT_RUN_ID': fields['CONTINUUM_PILOT_RUN_ID']}, {'CONTINUUM_PILOT_ADMISSION': '/admission',
                                    'CONTINUUM_PILOT_RUN_ID': fields['CONTINUUM_PILOT_RUN_ID']}):
            with self.subTest(environment=environment), patch.dict(os.environ, environment,
                                                                   clear=True), \
                    patch.object(legacy_input, 'start') as legacy, \
                    self.assertRaises(SystemExit):
                continuum.cli(['experiment.yaml'])
            legacy.assert_not_called()

    def test_runner_cli_handoff_publishes_exact_nonce_and_real_fresh_phase_receipt(self):
        """The existing admitted CLI publishes the runner-selected invocation ID."""
        fixture = pilot_case(self)
        source = fixture.fresh_case(software=False, delete=True)
        prepared = prepare_lock(resolve_experiment(source))
        nonce = 'a0000000000040008000000000000001'
        output = io.StringIO()
        with patch.dict(os.environ, {'CONTINUUM_PILOT_RUN_ID': nonce,
            'CONTINUUM_PILOT_EXPECTED_LOCK_SHA256':
                'sha256:'+hashlib.sha256(prepared.serialized).hexdigest()}), redirect_stdout(output):
            self.assertEqual(fixture.invoke(installed_runtime=True, source=source, cli=True), 0)
        expected = fixture.evidence/nonce/'phase_leg.json'
        self.assertEqual(output.getvalue().strip(), str(expected))
        self.assertEqual(json.loads(expected.read_bytes())['run_id'],
                         'a0000000-0000-4000-8000-000000000001')

    def test_positional_retained_benchmark_reports_real_portable_acceptance(self):
        for delete in (False, True):
            with self.subTest(delete=delete):
                fixture = pilot_case(self)
                with patch.object(legacy_input, "start") as legacy:
                    self.assertEqual(fixture.benchmark_continuation(
                        ordinary=True, delete=delete, cli=True), 0)
                legacy.assert_not_called()
    def test_positional_fresh_phase_routes_publish_real_receipts_without_benchmark(self):
        for software in (False, True):
            for delete in (False, True):
                with self.subTest(software=software, delete=delete):
                    fixture = pilot_case(self)
                    source = fixture.fresh_case(software=software, delete=delete)
                    with patch.object(legacy_input, 'start') as legacy:
                        self.assertEqual(fixture.invoke(installed_runtime=True, source=source,
                                                        cli=True), 0)
                    legacy.assert_not_called()
                    fixture.runtime_load.assert_not_called()
                    self.assertNotIn('benchmark', fixture.events)
                    self.assertNotIn('preflight', fixture.events)
                    receipt, = fixture.evidence.glob('*/phase_leg.json')
                    document = json.loads(receipt.read_bytes())
                    self.assertEqual(document['requested_targets'],
                                     ['infrastructure', 'software'] if software
                                     else ['infrastructure'])
                    self.assertEqual(document['guests'], 'deleted' if delete
                                     else 'intentionally-retained')
                    self.assertEqual(document['deployment_teardown']['requested'], delete)
                    for event in ('preflight', 'budget', 'registry preflight', 'registry',
                                  'stage', 'sshd', 'forwards'):
                        self.assertNotIn(event, fixture.events)
                    fixture.effects['RegctlTransport'].assert_not_called()

    def _check_phase_report(self, completion, status=1):
        """Print a receipt path only for a successful, verified phase."""
        with redirect_stdout(io.StringIO()) as output:
            # pylint: disable-next=protected-access
            self.assertEqual(continuum._report_pilot_result(completion), status)
        name = "phase_leg.json" if completion.targets else "retained_leg.json"
        self.assertEqual(output.getvalue(), "" if status else f"{completion.directory / name}\n")

    def test_fresh_phase_report_requires_matching_saved_lock_state_and_policy(self):
        """Reject altered canonical receipts and incomplete snapshots."""
        fixture = pilot_case(self)
        source = fixture.fresh_case(software=True, delete=False)
        result = fixture.invoke(installed_runtime=True, source=source)
        receipt = result.directory / 'phase_leg.json'
        original = receipt.read_bytes()
        self._check_phase_report(result, 0)
        variants = (
            {'requested_targets': ['infrastructure']}, {'guests': 'deleted'},
            {'phase_completed': 'infrastructure'}, {'temporary_resource_cleanup': 'failed'},
            {'deployment_teardown': {'requested': True, 'status': 'succeeded'}},
            {'primary_failure_type': 'OSError'}, {'uncertain_resources': ['qemu']},
            {'lock_sha256': 'sha256:' + 'a' * 64},
            {'deployment_state': {'path': '../state', 'size': 1, 'sha256': 'sha256:' + 'a' * 64}},
        )
        for changes in variants:
            with self.subTest(changes=changes):
                document = json.loads(original)
                document.update(changes)
                receipt.write_bytes(canonical_json(document) + b'\n')
                self._check_phase_report(result)
        receipt.write_bytes(original)
        for name in ('experiment_lock.json', 'deployment_state.json', 'phase_leg.json'):
            path = result.directory / name
            raw = path.read_bytes()
            path.write_bytes(raw + b' ')
            self._check_phase_report(result)
            saved = path.rename(path.with_suffix('.saved'))
            self._check_phase_report(result)
            saved.rename(path)
            path.write_bytes(raw)
        self._check_phase_report(result, 0)
        self._check_phase_report(replace(result, phase_completed='infrastructure'))
        self._check_phase_report(replace(result, delete_requested=True))

    def test_phase_report_rejects_fifo_before_reading_the_lock(self):
        """Reject a non-file without waiting for a writer."""
        fixture = pilot_case(self)
        source = fixture.fresh_case(software=False, delete=True)
        result = fixture.invoke(installed_runtime=True, source=source)
        lock = result.directory / "experiment_lock.json"
        lock.unlink()
        os.mkfifo(lock, 0o600)
        # Intercept the old blocking open while exercising the private nonblocking reader.
        with patch.object(Path, "read_text", side_effect=AssertionError("unsafe FIFO read")):
            self._check_phase_report(result)

    def test_positional_cli_runs_one_endpoint_selected_ordinary_runtime_offline(self):
        for repository in ("docker.io/redplanet00/ordinary-fixture", "docker.io/library/busybox"):
            with self.subTest(repository=repository):
                fixture = pilot_case(self)
                source = fixture.ordinary_endpoint(repository + "@sha256:" + "a" * 64)
                with (
                    patch.object(continuum, "_report_pilot_result", return_value=0) as report,
                    patch.object(legacy_input, "start") as legacy,
                ):
                    self.assertEqual(fixture.invoke(
                        installed_runtime=True, source=source, cli=True,
                    ), 0)
                legacy.assert_not_called()
                fixture.runtime_load.assert_called_once()
                report.assert_called_once_with(fixture.record.directory)
                self.assertEqual(fixture.record.benchmark.procedure_id, "ordinary_workload")
                self.assertEqual(fixture.record.cleanup, "verified")

    def test_admitted_cli_leaves_benchmark_binding_to_the_resolved_selection(self):
        with (
            patch("modules.pilot_execution.run_pilot", return_value=Path("/saved/result.json"))
            as run,
            patch.object(continuum, "_report_pilot_result", return_value=0),
        ):
            self.assertEqual(
                continuum._run_canonical("case.yaml", verbose=False), 0,
            )
        self.assertEqual(run.call_args.args, ("case.yaml",))
        self.assertEqual(set(run.call_args.kwargs), {"repo_root", "attest_sshd", "output_dir"})

    def test_ordinary_cli_routes_before_legacy_config(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(continuum, "_run_canonical", return_value=0) as run,
            patch.object(legacy_input, "start") as legacy,
        ):
            self.assertEqual(continuum.cli(["experiment.yml", "-v"]), 0)
        run.assert_called_once_with("experiment.yml", output_dir=None, verbose=True, handoff={})
        legacy.assert_not_called()

    def test_selected_tools_fail_at_the_cli_before_host_observation(self):
        """Missing and unsafe tool paths must fail before contacting any owner."""
        fixture = pilot_case(self)
        source = fixture.fresh_case()
        environment = fixture.root / "environment.yaml"
        document = yaml.safe_load(environment.read_bytes())
        tools = document["provider"]["config"]["tools"]
        alias = fixture.root / "manifest-link"
        alias.symlink_to(fixture.python_manifest)
        for value, reason in (
            (None, "required by selected phases"),
            (str(fixture.root), "regular file"),
            (str(alias), "canonical absolute path"),
            ("relative", "absolute lexical local file path"),
            (False, "absolute lexical local file path"),
        ):
            if value is None:
                del tools["guest_python_manifest"]
            else:
                tools["guest_python_manifest"] = value
            environment.write_text(yaml.safe_dump(document))
            with (
                self.subTest(value=value),
                patch.dict(os.environ, {}, clear=True),
                patch.object(runtime, "observe_owners") as observe,
                patch.object(runtime, "deploy") as deploy,
                self.assertLogs(level="ERROR") as logs,
            ):
                self.assertEqual(continuum.cli([str(source)]), 1)
                self.assertIn("guest_python_manifest", logs.output[0])
                self.assertIn(reason, logs.output[0])
                observe.assert_not_called()
                deploy.assert_not_called()
        self.assertEqual(list(fixture.base.iterdir()), [])
        self.assertEqual(list(fixture.evidence.iterdir()), [])

    def test_retired_admission_selector_rejects(self):
        for value in ("", "/old/receipt.json"):
            with patch.dict(os.environ, {"CONTINUUM_PILOT_ADMISSION": value}), \
                    self.assertRaises(SystemExit):
                continuum.cli(["experiment.yml"])

    def test_canonical_failure_cannot_fall_through_to_legacy(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(continuum, "_run_canonical", side_effect=ValueError("bad inputs")),
            patch.object(legacy_input, "start") as legacy,
            self.assertLogs(level="ERROR") as logs,
        ):
            self.assertEqual(continuum.cli(["experiment.yml"]), 1)
        self.assertIn("bad inputs", logs.output[0])
        legacy.assert_not_called()

    def test_receipt_acceptance_controls_exit(self):
        result_path = Path("/evidence/result.json")
        for passed in (True, False):
            with (
                self.subTest(passed=passed),
                patch("builtins.print") as print_receipt,
                patch("modules.benchmarks.result_bundle.load_result_bundle",
                      return_value={"acceptance": {"passed": passed}}) as load,
            ):
                self.assertEqual(continuum._report_pilot_result(result_path), int(not passed))
                load.assert_called_once_with(result_path.parent)
                print_receipt.assert_called_once_with(result_path)

    def test_retained_result_requires_success_and_a_saved_matching_receipt(self):
        """Validate an actual saved leg against the completion and changed artifacts."""
        # pylint: disable=protected-access
        fixture = pilot_case(self)
        with patch.object(
            continuum, "_report_pilot_result", wraps=continuum._report_pilot_result,
        ) as report:
            self.assertEqual(fixture.benchmark_continuation(
                producer="retained", produce_entries=True, cli=True,
            ), 0)
        infrastructure, result, _ = (call.args[0] for call in report.call_args_list)
        directory = fixture.cli_paths["software"]
        self.assertEqual(result.directory, directory)
        self._check_phase_report(result, 0)
        experiment = result.prepared.experiment
        source, *profiles = experiment.sources
        other = prepare_lock(replace(
            experiment, sources=(replace(source, sha256="a" * 64), *profiles),
        ))
        self.assertEqual(other.resume_fingerprint, result.prepared.resume_fingerprint)
        for changes in (
            {"phase_completed": infrastructure.phase_completed},
            {"phase_completed": None},
            {"run_id": infrastructure.run_id},
            {"prepared": other},
            {"cleanup": "unverified"},
            {"guests": "unverified"},
            {"primary_failure": RuntimeError("phase failed")},
            {"cleanup_failures": (("registry", RuntimeError("cleanup")),)},
            {"uncertain_resources": ("qemu",)},
        ):
            with self.subTest(changes=changes):
                self._check_phase_report(replace(result, **changes))

        for name in ("deployment_state.json", "experiment_lock.json", "retained_leg.json"):
            with self.subTest(file=name):
                path = directory / name
                original = path.read_bytes()
                try:
                    path.write_bytes(b"{")
                    self._check_phase_report(result)
                finally:
                    path.write_bytes(original)

    def test_retained_failure_reports_only_a_published_evidence_location(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(__file__).resolve().parents[2] / "configs/experiments/template.yaml"
            prepared = prepare_lock(resolve_experiment(source))
            result = RetainedLegCompletion(
                "run", Path(directory), prepared, "infrastructure",
                "unverified", "unverified", RuntimeError("software failed"), (), ("qemu",),
            )
            failure = RetainedLegFailure(result)
            for saved in (False, True):
                with self.subTest(saved=saved):
                    receipt = result.directory / "retained_leg.json"
                    if saved:
                        receipt.write_text("{}")
                    with (
                        patch("modules.pilot_execution.run_pilot", side_effect=failure),
                        patch.object(continuum.logging, "error") as log,
                        self.assertRaises(RetainedLegFailure),
                    ):
                        continuum._run_canonical("case.yaml", verbose=False)
                    self.assertEqual(
                        any(str(receipt) in str(call) for call in log.call_args_list), saved,
                    )
