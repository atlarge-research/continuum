# First experiment

## Prepare Python

From the repository root, create a Python 3.12 environment in an unused directory. If a Python 3.12 virtual environment is already active, start at the install command.

```sh
python3.12 -m venv "$HOME/venvs/continuum"
. "$HOME/venvs/continuum/bin/activate"
python3 -m pip install -r requirements.txt
python3 -m pip check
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

Use an authorized Ubuntu 22.04 host with [normal-user setup](smoke_runner_isolation.md#setup-and-verification), including the Ansible collections. Use the [pinned guest Python archive and manifest](smoke_runner_isolation.md#bundle-identity) from the operator or [rebuild them offline](smoke_runner_isolation.md#rebuild-from-local-inputs). Verify both files before launch.

Keep these three files together in a private directory outside the checkout. Use a separate runtime directory with a path libvirt can traverse.

1. Copy the [one-VM example](../../configs/experiments/smoke/infra_one_vm.yaml) to `experiment.yaml`. Set `use.environment` to `./environment.yaml` and `use.software` to `./software.yaml`.
2. Copy the [QEMU profile](../../configs/profiles/environment/local-qemu.yaml) to `environment.yaml`. Under `provider.config`, set `guest_release: '22.04'`, `delete_on_exit: true` and the [allocated bridge, gateway and address blocks](configuration_reference.md#configure-the-qemu-environment). Point `base_path` at that empty, owner-controlled runtime directory. Under `provider.config.tools`, set absolute paths for `guest_python_bundle` and `guest_python_manifest`.
3. Copy the [empty software profile](../../configs/profiles/software/none.yaml) to `software.yaml`.

Repeat the offline command with the absolute path to `experiment.yaml` in place of `configs/experiments/template.yaml`. Expect `infrastructure` and `1 cloud-1 2 2.0`.

Activate the qualified environment on the host. Set `runtime` to the same absolute path as `base_path`. Check the installed collection versions against [the two pins](../../collections/requirements.yml) and verify host access.

```sh
runtime=/path/to/runtime
ansible-galaxy collection list
CONTINUUM_SMOKE_BASE_ROOT="$runtime" CONTINUUM_SMOKE_PYTHON="$VIRTUAL_ENV/bin/python3" sh scripts/test/setup_agent_host.sh verify
virsh -r -c qemu:///system list --all --uuid
```

Record the inventory and complete [host admission](smoke_runner_isolation.md#canonical-multi-host-admission), including account exclusivity and separate addresses for the temporary base and the workload VM. The [pinned base recipe](../architecture/qemu_cache_contract.md#baked-inputs) removes the static Netplan file before shutdown while keeping the current SSH connection active. Reuse requires a ready marker with seed policy 2.

Monitor both addresses during boot and check them again after teardown. Record each live guest’s MAC with `virsh -r -c qemu:///system domiflist <domain>` and compare it with the neighbor entries for its address. Keep both addresses reserved until the checks pass. If either address appears with an unexpected MAC, preserve the observations and resolve the conflict before reuse, even if the entry later disappears.

Run from the checkout. Keep `--output-dir` outside `base_path`. Choose a new path under a trusted existing parent or a directory you own with mode `0700`.

```sh
python3 continuum.py /path/to/private/experiment.yaml --output-dir /path/to/private/results
```

## Read the result

On success the CLI prints the path to `phase_leg.json`. Exit status must be zero. In the same directory, compare `invocation.json` with the launcher, workspace, host and two assigned addresses. Check the three source files and VM specification against `experiment_lock.json`. Look for the base and guest interpreter observations in `python-base-<name>.json` and `python-vm-1.json`.

Expect `phase_completed: infrastructure`, `guests: deleted`, `temporary_resource_cleanup: verified` and `deployment_teardown` with `requested: true` and `status: succeeded`. Check that `primary_failure_type` is null and both `cleanup_failures` and `uncertain_resources` are empty. Repeat the system libvirt inventory command. Verify that the guest UUID in `deployment_state.json` is absent and every protected UUID remains. The snapshot, cached images and workspace files can survive guest deletion.

For early failures, read the CLI output. After VM creation, check the phase result, playbook output and `python-vm-<id>.json` observations where available. Keep them together and use [pinned SSH for diagnosis](vm_debugging_runbook.md). For benchmarks and retained runs see [results](cheatsheet.md#find-evidence) and [continuation and cleanup](../architecture/runtime_execution_pipeline.md#continuation-and-cleanup).

## Diagnose a runtime directory refusal

For `Untrusted or untraversable QEMU owner parent`, use `namei -l /path/to/runtime` on `base_path` to locate the component blocking libvirt. Check ownership and traversal up the entire path. Mode `0711` can admit a new, empty, owner-controlled runtime root when its parents satisfy the host requirements. Keep results private and leave unrelated directories unchanged. [Worked example](../development/rework_release_handoff.md#provisioning-and-teardown)
