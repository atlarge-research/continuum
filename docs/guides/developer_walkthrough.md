# First experiment

## Prepare Python

From the repository root, create a Python 3.12 environment in an unused directory. If one is already active, start at the install command.

```sh
python3.12 -m venv "$HOME/venvs/continuum"
. "$HOME/venvs/continuum/bin/activate"
python3 -m pip install -r requirements.txt
python3 continuum.py --help
```

## Plan two VMs offline

Inspect the [template](../../configs/experiments/template.yaml) without contacting a host or creating VMs. The resolver combines the experiment with its [environment](../../configs/profiles/environment/local-qemu.yaml) and [software](../../configs/profiles/software/k8s-endpoint-runtime.yaml) profiles. The following Python example prints the planned phases, then each VM’s ID, cluster, cores and memory in GiB.

```sh
python3 - configs/experiments/template.yaml <<'PY'
import sys
from pathlib import Path
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock

prepared = prepare_lock(resolve_experiment(Path(sys.argv[1])))
print(*prepared.plan.targets)
for vm in prepared.experiment.infrastructure.resources:
    print(vm.vm_id, vm.cluster_id, vm.spec.cores, vm.spec.memory_gb)
PY
```

```text
infrastructure software
1 cloud-1 4 16.0
2 endpoint-1 1 2.0
```

Use the template for offline planning. A live run requires host admission, a supported topology and pinned artifacts. See the [YAML reference](configuration_reference.md) for phase and module requirements.

## Run one QEMU guest

Use an authorized Ubuntu 22.04 host with [normal-user setup](smoke_runner_isolation.md#setup-and-verification), including the Ansible collections. Get the [pinned guest Python archive and manifest](smoke_runner_isolation.md#bundle-identity) from the operator. They are currently private prerequisites. Stop before launch if either is unavailable.

In a private directory outside the checkout, prepare three files.

1. Copy the [one-VM example](../../configs/experiments/smoke/infra_one_vm.yaml) to `experiment.yaml`. Set `use.environment` to `./environment.yaml` and `use.software` to `./software.yaml`.
2. Copy the [QEMU profile](../../configs/profiles/environment/local-qemu.yaml) to `environment.yaml`. Under `provider.config`, set `guest_release: '22.04'`, `delete_on_exit: true` and the [allocated bridge, gateway and address blocks](configuration_reference.md#configure-the-qemu-environment). Point `base_path` at an existing empty directory you own that libvirt can traverse. Under `provider.config.tools`, set absolute paths for `guest_python_bundle` and `guest_python_manifest`.
3. Create `software.yaml` with an empty module list.

```yaml
schema_version: 1
kind: ContinuumSoftware
software:
  modules: []
```

Repeat the offline command with the absolute path to `experiment.yaml` in place of `configs/experiments/template.yaml`. Expect `infrastructure` and `1 cloud-1 2 2.0`.

Complete [host admission](smoke_runner_isolation.md#canonical-multi-host-admission), including ownership, addresses and account exclusivity. Run from the checkout with the qualified launcher. Substitute your paths. Keep `--output-dir` separate from `base_path`. Choose a new path under an existing trusted parent or a directory you own with mode `0700`.

```sh
python3 continuum.py /path/to/private/experiment.yaml --output-dir /path/to/private/results
```

## Read the result

In the reported invocation directory, check `invocation.json` for the launcher, workspace, host and addresses. Compare `experiment_lock.json` with the intended inputs. For this one-VM run, expect `phase_leg.json` to report `phase_completed: infrastructure`, `temporary_resource_cleanup: verified` and `deployment_teardown` with status `succeeded`. Verify teardown against the host inventory. `deployment_state.json` is a snapshot.

For early failures, read the CLI output. After VM creation, check the phase result, playbook output and `python-vm-<id>.json` observations where available. Keep them together and use [pinned SSH for diagnosis](vm_debugging_runbook.md). For benchmarks and retained runs see [results](cheatsheet.md#find-evidence) and [continuation and cleanup](../architecture/runtime_execution_pipeline.md#continuation-and-cleanup).

## Diagnose a runtime directory refusal

For `Untrusted or untraversable QEMU owner parent`, use `namei -l /path/to/runtime` on `base_path` to locate the component blocking libvirt. Check ownership and traversal up the entire path. Mode `0711` can admit a new, empty, owner-controlled runtime root when its parents satisfy the host requirements. Keep results private and leave unrelated directories unchanged. [Worked example](../development/rework_release_handoff.md#provisioning-and-teardown)
