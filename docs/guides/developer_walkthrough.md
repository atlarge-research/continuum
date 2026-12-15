# Developer walkthrough

From a clean checkout, use a Python 3.12 environment with the repository requirements. For live QEMU, use a provisioned Ubuntu 22.04 physical host and the qualified normal-user launcher. The host setup guide covers KVM and system libvirt access, guest Python inputs and workspace permissions. [Host setup](smoke_runner_isolation.md#setup-and-verification)

Install the requirements into the selected environment from the repository root.

```sh
python3 -m pip install -r requirements.txt
```

## Check the checkout offline

Run these from the repository root in the Python environment. The tests exercise module validation and the runner's local boundaries without creating VMs.

```sh
python3 continuum.py --help
env PYTHONPATH=. python3 -m unittest tests.unit.test_resolved_experiment tests.unit.test_owned_plan tests.integration.test_example_configs
```

## Run one QEMU guest

Copy the [one-VM smoke example](../../configs/experiments/smoke/infra_one_vm.yaml) to `experiment.yaml` in a private input directory. Keep its two vCPUs, 2 GiB of memory and infrastructure-only target. Set `use.environment` to `./environment.yaml` and `use.software` to `./software.yaml`.

Copy the [local QEMU environment](../../configs/profiles/environment/local-qemu.yaml) beside the experiment. Set `guest_release: '22.04'` and `delete_on_exit: true` under `provider.config`. Set the dedicated `base_path`, bridge, gateway, guest and base IP blocks from your host allocation, and the pinned guest Python bundle and manifest paths under `provider.config.tools`. Use an empty, owner-controlled runtime directory that libvirt can traverse. Mode `0711` allows traversal for the dedicated root when each parent satisfies the host guide. Use a separate private output directory and a normal account with no competing Continuum invocation. Follow the host guide for address and guest ownership checks. [Host admission](smoke_runner_isolation.md#canonical-multi-host-admission)

Create `software.yaml` beside the experiment with an empty module list for this infrastructure run.

```yaml
schema_version: 1
kind: ContinuumSoftware
software:
  modules: []
```

Check the copied files offline from the repository root. This validates composition and planning without provisioning or host admission.

```sh
python3 -c 'from pathlib import Path
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
plan = prepare_lock(resolve_experiment(Path("/path/to/private/experiment.yaml"))).plan
print(plan.targets)'
```

Expect `('infrastructure',)`. With an authorized host allocation and the [required checks](smoke_runner_isolation.md#canonical-multi-host-admission), run from the checkout with the qualified launcher. Substitute the same private input path and a separate output location.

```sh
python3 continuum.py /path/to/private/experiment.yaml --output-dir /path/to/private/results
```

## Read the result

Open the invocation directory under the output path. `invocation.json` binds the launcher, workspace, physical owner and assigned addresses. `experiment_lock.json` records the resolved experiment. `phase_leg.json` records the completed phase, any primary failure and cleanup. A successful example reports `phase_completed: infrastructure`, `temporary_resource_cleanup: verified` and requested `deployment_teardown` with status `succeeded`. Compare the recorded guest identities with the host inventory. `deployment_state.json` is a recorded snapshot.

For a failure before admission, start with the CLI output. After VM creation, use the same invocation's phase result, playbook output and `python-vm-<id>.json` observations, when available, to identify the affected guest. Use the runtime's pinned SSH trust files for access. Keep the result directory and CLI output together when reporting a failure. [VM debugging](vm_debugging_runbook.md)

## Diagnose a runtime directory refusal

The first node1 cache test on `1b739f1` stopped before creating a VM with `Untrusted or untraversable QEMU owner parent`. The path named in the error was the freshly created runtime directory, which had mode `0700`. Use `namei -l /path/to/runtime` on your `provider.config.base_path` to identify the exact path component and check its owner and traversal permissions. If the directory is your new empty runtime and its parents satisfy the host guide, prepare it with mode `0711` and retry. Keep result directories private. The node1 run admitted the corrected runtime directory and completed both the cold and warm runs. [Recorded node1 run](../development/rework_release_handoff.md#provisioning-and-teardown)
