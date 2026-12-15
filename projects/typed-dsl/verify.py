"""Verify the typed authoring case through the local compiler and Continuum resolver."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

import yaml

PROJECT = Path(__file__).resolve().parent
ROOT = PROJECT.parents[1]
sys.path.insert(0, str(ROOT))

# This project is runnable directly from its own directory.
# pylint: disable=wrong-import-position
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration.yaml_io import load_yaml_source
# pylint: enable=wrong-import-position

NODE = PROJECT / ".toolchain/node/bin/node"
NPM = PROJECT / ".toolchain/node/lib/node_modules/npm/bin/npm-cli.js"
TSC = PROJECT / "node_modules/typescript/bin/tsc"
EXPECTED_WORKLOAD = {
    "frequency": 5,
    "duration": 300,
    "applications_per_worker": 1,
    "application_worker_cpu": 3.5,
    "application_worker_memory": 3.5,
    "application_endpoint_cpu": 1,
    "application_endpoint_memory": 1,
}


def command(argv):
    """Use the exact local runtime and capture complete compiler diagnostics."""
    return subprocess.run(
        [str(arg) for arg in argv], cwd=PROJECT, capture_output=True, text=True,
        timeout=120, check=False,
        env={**os.environ, "PATH": str(NODE.parent) + os.pathsep + os.defpath},
    )


class TypedDslTests(unittest.TestCase):
    """Exercise authoring, validation and planning without provisioning."""

    @classmethod
    def setUpClass(cls):
        for path in (NODE, NPM, TSC):
            if not path.is_file():
                raise RuntimeError(
                    f"Missing project-local tool {path}. "
                    "Follow docs/projects/typed-dsl.md acquisition steps."
                )
        checks = (
            ([NODE, "--version"], "v24.22.2"),
            ([NODE, NPM, "--version"], "11.19.1"),
            ([NODE, TSC, "--version"], "Version 5.9.3"),
        )
        for argv, expected in checks:
            result = command(argv)
            if result.returncode or result.stdout.strip() != expected:
                raise RuntimeError(f"Unexpected tool version for {argv}: {result}")
        generated = PROJECT / ".generated"
        generated.mkdir(exist_ok=True)
        # unittest owns cleanup even if class setup subsequently fails.
        cls.workspace = tempfile.TemporaryDirectory(dir=generated)  # pylint: disable=consider-using-with
        cls.addClassCleanup(cls.workspace.cleanup)
        cls.output = Path(cls.workspace.name)
        result = command([NODE, TSC, "--project", "tsconfig.json",
                          "--outDir", cls.output / "positive"])
        if result.returncode:
            raise AssertionError(
                f"Positive example did not compile:\n{result.stdout}{result.stderr}"
            )
        emitted = command([NODE, cls.output / "positive/author.js"])
        if emitted.returncode:
            raise AssertionError(f"Emitter failed:\n{emitted.stdout}{emitted.stderr}")
        cls.generated = cls.output / "generated.yaml"
        cls.generated.write_text(emitted.stdout, encoding="utf-8")

    def test_independent_reference_has_identical_resolved_settings_and_plan(self):
        """Preserve the historical case and all resolved execution semantics."""
        actual = resolve_experiment(self.generated)
        expected = resolve_experiment(PROJECT / "reference.yaml")
        actual_payload = json.loads(prepare_lock(actual).serialized)["payload"]
        expected_payload = json.loads(prepare_lock(expected).serialized)["payload"]
        for key in ("settings", "plan", "resume_fingerprint"):
            self.assertEqual(actual_payload[key], expected_payload[key], key)
        self.assertNotEqual(actual_payload["sources"][0], expected_payload["sources"][0])
        settings = actual_payload["settings"]
        self.assertEqual(settings["run"]["targets"], ["infrastructure", "software", "benchmark"])
        resources = settings["infrastructure"]["resources"]
        self.assertEqual(
            [(vm["vm_id"], vm["tier"], vm["tags"].get("role"),
              vm["spec"]["cores"], vm["spec"]["memory_gb"], vm["spec"]["cpu_quota"])
             for vm in resources],
            [(1, "cloud", "controller", 4, 4, 1),
             (2, "cloud", "worker", 4, 4, 1),
             (3, "endpoint", None, 1, 1, 0.5)],
        )
        self.assertEqual(settings["infrastructure"]["network"],
                         {"emulation": True, "wireless_preset": "4g", "overrides": {}})
        self.assertEqual(dict(actual.benchmark.config), EXPECTED_WORKLOAD)
        self.assertEqual(actual.benchmark.assigned_vm_ids, (2,))
        self.assertEqual([(module.id, module.assigned_vm_ids) for module in actual.software],
                         [("k8s-main", (1, 2)), ("endpoint-runtime", (3,))])
        phases = prepare_lock(actual).plan.phases
        self.assertEqual(phases[-1].actions[0].action.vm_ids, (2, 3))

    def test_frequency_type_error_prevents_all_javascript_emission(self):
        """A numeric field type error must prevent runnable compiler output."""
        output = self.output / "negative"
        result = command([
            NODE, TSC, "--strict", "--noEmitOnError", "--module", "NodeNext",
            "--target", "ES2022", "--types", "node", "--outDir", output,
            "tests/type-error.ts",
        ])
        self.assertNotEqual(result.returncode, 0)
        diagnostics = result.stdout + result.stderr
        failures = re.findall(r"type-error.ts\((\d+),\d+\): error TS2322:", diagnostics)
        lines = (PROJECT / "tests/type-error.ts").read_text().splitlines()
        self.assertTrue(any("frequency:" in lines[int(line) - 1] for line in failures),
                        diagnostics)
        self.assertIn("Type 'string' is not assignable to type 'number'", diagnostics)
        self.assertEqual(list(output.rglob("*.js")), [], diagnostics)

    def runtime_inputs(self, suffix):
        """Provide explicit lightweight profiles and fake immutable pins without host effects."""
        software = yaml.safe_load((ROOT / 'configs/profiles/software/k8s-endpoint-runtime.yaml')
                                  .read_text())
        software['software']['modules'][0]['id'] = 'runtime-k8s'
        profile = self.output / (suffix + '-software.yaml')
        profile.write_text(yaml.safe_dump(software))
        pins = {role: {'source_ref': f'registry.example/{role}@sha256:' + digit * 64,
                       'config_digest': 'sha256:' + config * 64}
                for role, digit, config in (('publisher', '1', '2'), ('subscriber', '3', '4'))}
        inputs = {'environment': 'local-qemu-netperf', 'software': str(profile),
                  'image_pins': pins}
        path = self.output / (suffix + '-inputs.json')
        path.write_text(json.dumps(inputs))
        return path, inputs

    def test_runtime_profiles_and_pins_match_independent_reference(self):
        """Runtime profiles/images retain all historical workload values."""
        path, inputs = self.runtime_inputs('runtime')
        emitted = command([NODE, self.output / 'positive/author.js', '--runtime-inputs', path])
        self.assertEqual(emitted.returncode, 0, emitted.stderr)
        generated = self.output / 'runtime-generated.yaml'
        generated.write_text(emitted.stdout)
        reference, _digest = load_yaml_source(PROJECT / 'reference.yaml')
        reference['use'] = {key: inputs[key] for key in ('environment', 'software')}
        reference['benchmark']['config']['image_pins'] = inputs['image_pins']
        expected_path = self.output / 'runtime-reference.yaml'
        expected_path.write_text(yaml.safe_dump(reference))
        actual = prepare_lock(resolve_experiment(generated))
        expected = prepare_lock(resolve_experiment(expected_path))
        left, right = (json.loads(lock.serialized)['payload'] for lock in (actual, expected))
        for key in ('settings', 'plan', 'resume_fingerprint'):
            self.assertEqual(left[key], right[key], key)
        self.assertEqual(dict(actual.experiment.benchmark.config),
                         {**EXPECTED_WORKLOAD, 'image_pins': inputs['image_pins']})
        self.assertEqual({image.role for image in actual.plan.phases[-1].images},
                         {'publisher', 'subscriber'})

    def test_unknown_or_incomplete_runtime_inputs_emit_no_yaml(self):
        """Input errors cannot produce a partially usable deployment document."""
        path, inputs = self.runtime_inputs('invalid')
        variants = [None, {**inputs, 'frequency': 99},
                    {**inputs, 'software': ''},
                    {**inputs, 'image_pins': {'publisher': inputs['image_pins']['publisher']}},
                    {**inputs, 'image_pins': {**inputs['image_pins'], 'combined': {}}}]
        for value in variants:
            with self.subTest(value=value):
                path.write_text(json.dumps(value))
                result = command([NODE, self.output / 'positive/author.js',
                                  '--runtime-inputs', path])
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, '')
        result = command([NODE, self.output / 'positive/author.js', '--unknown-option'])
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '')

    def test_runtime_pin_semantics_remain_owned_by_continuum(self):
        """The authoring handoff leaves digest validation to the ordinary resolver."""
        path, inputs = self.runtime_inputs('semantic')
        inputs['image_pins']['publisher']['config_digest'] = 'not-a-digest'
        path.write_text(json.dumps(inputs))
        emitted = command([NODE, self.output / 'positive/author.js', '--runtime-inputs', path])
        self.assertEqual(emitted.returncode, 0, emitted.stderr)
        generated = self.output / 'bad-runtime-pin.yaml'
        generated.write_text(emitted.stdout)
        with self.assertRaisesRegex(ValueError, 'image_pins'):
            resolve_experiment(generated)

    def test_numeric_zero_frequency_is_rejected_by_continuum(self):
        """The ordinary resolver owns numeric validation after compilation."""
        experiment, _digest = load_yaml_source(self.generated)
        invalid = copy.deepcopy(experiment)
        invalid["benchmark"]["config"]["frequency"] = 0
        path = self.output / "invalid-frequency.yaml"
        path.write_text(yaml.safe_dump(invalid), encoding="utf-8")
        with self.assertRaisesRegex(
            ValueError, r"benchmark.config.frequency: must be integer >= 1"
        ):
            resolve_experiment(path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
