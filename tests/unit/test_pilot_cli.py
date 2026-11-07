"""Offline routing checks for the staged normal Continuum CLI."""

import argparse
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import continuum


class PilotCLITests(unittest.TestCase):
    def test_admission_routes_before_legacy_config_and_logging(self):
        with (
            patch.dict(os.environ, {"CONTINUUM_PILOT_ADMISSION": "/approved/admission.json"}),
            patch.object(continuum, "_run_admitted_pilot", return_value=0) as pilot,
            patch.object(continuum.input, "start") as legacy,
            patch.object(continuum, "set_logging") as legacy_logging,
        ):
            self.assertEqual(continuum.cli(["experiment.yml", "-v"]), 0)
        pilot.assert_called_once_with("experiment.yml", "/approved/admission.json", verbose=True)
        legacy.assert_not_called()
        legacy_logging.assert_not_called()

    def test_empty_admission_cannot_fall_through_to_legacy(self):
        with (
            patch.dict(os.environ, {"CONTINUUM_PILOT_ADMISSION": ""}),
            patch.object(continuum.input, "start") as legacy,
            self.assertLogs(level="ERROR"),
        ):
            self.assertEqual(continuum.cli(["experiment.yml"]), 1)
        legacy.assert_not_called()

    def test_pilot_failure_cannot_fall_through_to_legacy(self):
        with (
            patch.dict(os.environ, {"CONTINUUM_PILOT_ADMISSION": "/approved/admission.json"}),
            patch.object(continuum, "_run_admitted_pilot", side_effect=ValueError("bad admission")),
            patch.object(continuum.input, "start") as legacy,
            self.assertLogs(level="ERROR") as logs,
        ):
            self.assertEqual(continuum.cli(["experiment.yml"]), 1)
        self.assertIn("bad admission", logs.output[0])
        legacy.assert_not_called()

    def test_absent_admission_keeps_legacy_entry(self):
        config = {}
        with (
            patch.dict(os.environ, clear=True),
            patch.object(continuum.input, "start", return_value=config) as legacy,
            patch.object(continuum.input, "print_input") as print_input,
            patch.object(continuum, "set_logging", return_value="timestamp"),
            patch.object(continuum, "main") as main,
        ):
            self.assertEqual(continuum.cli(["experiment.yml", "--verbose"]), 0)
        parser, source = legacy.call_args.args
        self.assertIsInstance(parser, argparse.ArgumentParser)
        self.assertEqual(source, "experiment.yml")
        print_input.assert_called_once_with({"timestamp": "timestamp"})
        main.assert_called_once_with(argparse.Namespace(config=config, verbose=True))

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
