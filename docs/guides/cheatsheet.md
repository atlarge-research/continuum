# Quick reference

Use the [walkthrough](developer_walkthrough.md) to create a private example, the [YAML reference](configuration_reference.md) for phase selection and the [plan](../rework_kickoff.md) for tested scope. Run commands from the reviewed checkout.

## Offline

```sh
python3 continuum.py --help
python3 continuum.py --plan configs/experiments/template.yaml
python3 scripts/test/run_tests.py --list-suites
env PYTHONPATH=. python3 -m unittest tests.integration.test_example_configs
scripts/test/run_cloud_static_audit.sh
```

## On an authorized physical host

Complete [setup and admission](smoke_runner_isolation.md) first. Use a qualified Python 3.12 environment. The CLI and operational suite below are separate examples and each requires its own allocation and inputs.

```sh
sh scripts/test/setup_agent_host.sh verify
sh scripts/test/run_smoke_host.sh check-prereqs --suite smoke
python3 continuum.py /absolute/private/experiment.yaml --output-dir /absolute/private/results
```

For the six [operational inputs](smoke_runner_isolation.md#scenarios-and-retained-results), prepare a private copy of [the manifest](../../scripts/test/test_manifest.json.example) and its composed experiments.

```sh
sh scripts/test/run_smoke_host.sh operational_regression --manifest /absolute/private/test-manifest.json
sh scripts/test/run_smoke_host.sh latest-result-summary benchmark_k8s_resume
sh scripts/test/run_smoke_host.sh latest-result-tail benchmark_k8s_resume stdout 2 --full
```

## Find evidence

| Question | Where to look |
| --- | --- |
| What did the CLI run? | Reported invocation under `--output-dir` or the sibling `<workspace-name>-results`. Start with `invocation.json` and `experiment_lock.json`. |
| What completed? | `phase_leg.json` or `retained_leg.json`, `deployment_state.json` where captured and the portable benchmark `result.json`. Check each failure and cleanup status. |
| What is still live? | Match actual guest UUIDs and disks on `qemu:///system` against `<base_path>/.continuum/state.json` and the current `experiment_lock.json` in the same directory. Use [pinned SSH](vm_debugging_runbook.md) only for the verified guest. |
| Did the links match? | Check [network evidence](NETWORK.md) for directed policies, rates and timing limits. |
| Did the suite pass? | Read every child summary, stdout, stderr and metadata entry. Check [acceptance](../development/rework_milestone_release_plan.md#5-exact-candidate-acceptance) and [troubleshooting](ISSUES.md). |
