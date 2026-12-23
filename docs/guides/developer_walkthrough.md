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

Inspect the [template](../../configs/experiments/template.yaml) without contacting a host or creating VMs. The resolver combines the experiment with its [environment](../../configs/profiles/environment/local-qemu.yaml) and [software](../../configs/profiles/software/k8s-endpoint-runtime.yaml) profiles. Use the same CLI for private configurations. With `--plan` it validates the input, resolves the requested phases and displays the VM specifications and resume fingerprint. It creates no invocation or result files. Use it separately from `--output-dir` and runner handoffs. Omit `--plan` only when ready to launch.

```sh
python3 continuum.py --plan configs/experiments/template.yaml
```

```text
Planned phases infrastructure software
VM Cluster vCPUs GiB Quota
1 'cloud-1' 4 16.0 1.0
2 'endpoint-1' 1 2.0 0.5
Resume fingerprint sha256:…
```

The quota applies to each vCPU. The fingerprint depends on resolved settings including local paths. It lets you compare the infrastructure and software required for [resume](#resume-image-classification). A match alone cannot confirm guest identity or readiness.

To edit all three templates together, copy the experiment and the [environment](../../configs/profiles/environment/template.yaml) and [software](../../configs/profiles/software/template.yaml) templates into a private directory as `experiment.yaml`, `environment.yaml` and `software.yaml`. Under `use`, set `environment: ./environment.yaml` and `software: ./software.yaml`. A bare `template` can select the experiment itself. The copied software template names its Kubernetes module `orchestrator-main` instead of `k8s-main`, so the fingerprint changes even with the same VMs. The [four-guest monitoring example](../../configs/experiments/parity/qemu_k8s_nobench/09_kubernetes_nobench.yaml) includes the extra worker needed for observability.

Planning does not check live capacity, runtime support or availability of pinned artifacts. A live run requires [host admission](smoke_runner_isolation.md). See the [YAML reference](configuration_reference.md) for phase and module requirements.

## Run one QEMU guest

Use an authorized Ubuntu 22.04 host with [normal-user setup](smoke_runner_isolation.md#setup-and-verification), including the Ansible collections. Use the [pinned guest Python archive and manifest](smoke_runner_isolation.md#bundle-identity) from the operator or [rebuild them offline](smoke_runner_isolation.md#rebuild-from-local-inputs). Verify both files before launch.

Keep these three files together in a private directory outside the checkout. Use a separate runtime directory with a path libvirt can traverse.

1. Copy the [one-VM example](../../configs/experiments/smoke/infra_one_vm.yaml) to `experiment.yaml`. Set `use.environment` to `./environment.yaml` and `use.software` to `./software.yaml`.
2. Copy the [QEMU profile](../../configs/profiles/environment/local-qemu.yaml) to `environment.yaml`. Under `provider.config`, set `guest_release: '22.04'`, `delete_on_exit: true` and the [allocated bridge, gateway and address blocks](configuration_reference.md#configure-the-qemu-environment). Point `base_path` at that empty, owner-controlled runtime directory. Under `provider.config.tools`, set absolute paths for `guest_python_bundle` and `guest_python_manifest`.
3. Copy the [empty software profile](../../configs/profiles/software/none.yaml) to `software.yaml`.

Repeat the offline command with the absolute path to `experiment.yaml` in place of `configs/experiments/template.yaml`. Expect `infrastructure` and `1 'cloud-1' 2 2.0 1.0`.

Activate the qualified environment on the host. Set `runtime` to the same absolute path as `base_path`. Check the installed collection versions against [the two pins](../../collections/requirements.yml) and verify host access.

```sh
runtime=/path/to/runtime
ansible-galaxy collection list
CONTINUUM_SMOKE_BASE_ROOT="$runtime" CONTINUUM_SMOKE_PYTHON="$VIRTUAL_ENV/bin/python3" sh scripts/test/setup_agent_host.sh verify
virsh -r -c qemu:///system list --all --uuid
```

Record the inventory and complete [host admission](smoke_runner_isolation.md#canonical-multi-host-admission), including account exclusivity and separate addresses for the temporary base and the workload VM. The [pinned base recipe](../architecture/qemu_cache_contract.md#baked-inputs) removes the static Netplan file before shutdown while keeping the current SSH connection active. Check the ready marker against the current policy before reuse.

Monitor both addresses during boot and check them again after teardown. Record each live guest’s MAC with `virsh -r -c qemu:///system domiflist <domain>` and compare it with the neighbor entries for its address. Keep both addresses reserved until the checks pass. If either address appears with an unexpected MAC, preserve the observations and resolve the conflict before reuse, even if the entry later disappears.

Run from the checkout. Keep `--output-dir` outside `base_path`. Choose a new path under a trusted existing parent or a directory you own with mode `0700`.

```sh
python3 continuum.py /path/to/private/experiment.yaml --output-dir /path/to/private/results
```

## Read the result

On success the CLI prints the path to `phase_leg.json`. Exit status must be zero. In the same directory, compare `invocation.json` with the launcher, workspace, host and two assigned addresses. Check the three source files and VM specification against `experiment_lock.json`. Look for the base and guest interpreter observations in `python-base-<name>.json` and `python-vm-1.json`.

Expect `phase_completed: infrastructure`, `guests: deleted`, `temporary_resource_cleanup: verified` and `deployment_teardown` with `requested: true` and `status: succeeded`. Check that `primary_failure_type` is null and both `cleanup_failures` and `uncertain_resources` are empty. Repeat the system libvirt inventory command. Verify that the guest UUID in `deployment_state.json` is absent and every protected UUID remains. The snapshot, cached images and workspace files can survive guest deletion.

For early failures, read the CLI output. After VM creation, check the phase result, playbook output and `python-vm-<id>.json` observations where available. Keep them together and use [pinned SSH for diagnosis](vm_debugging_runbook.md). For benchmarks and retained runs see [results](cheatsheet.md#find-evidence) and [continuation and cleanup](../architecture/runtime_execution_pipeline.md#continuation-and-cleanup).

## Run an external program

Use a fresh private copy of the [one-guest setup](#run-one-qemu-guest), with a new allocation and output directory. This example runs [BusyBox 1.37.0](https://hub.docker.com/_/busybox) on a Jammy endpoint. It needs no Kubernetes cluster. Use non-secret arguments only. The lock and results record them.

1. Copy the [endpoint profile](../../configs/profiles/software/endpoint-runtime.yaml) as `software.yaml`. Keep the two cores and 2 GiB. In `experiment.yaml` change the cluster ID to `endpoint-1`, its tier to `endpoint` and `run.targets` to `[infrastructure, software, benchmark]`.
2. In `environment.yaml` set `provider.config.tools.regctl` to the absolute path of the Linux/amd64 [v0.11.6 binary](https://github.com/regclient/regclient/releases/tag/v0.11.6). Check its [SHA-256](../../infrastructure/pinned_image_registry.py). The coordinator needs anonymous TLS access to Docker Hub, the [pinned Distribution image](../../infrastructure/owned_registry.py) in its local Docker cache and an available [registry port](configuration_reference.md#configure-the-qemu-environment).
3. Add this top-level block to `experiment.yaml`. The two digests identify the Linux/amd64 manifest and its configuration.

```yaml
benchmark:
  id: external
  type: ordinary_workload
  assign_to:
    match: {cluster: endpoint-1}
  config:
    argv: [/bin/echo, continuum-ordinary]
    timeout_seconds: 15
    image_pins:
      workload:
        source_ref: docker.io/library/busybox@sha256:aa0fa572d0630601cc88d8f42cd617c4703cef2448bef4a1dbfdcd7c64c39e8a
        config_digest: sha256:6829467b9c16a1c6e24da47133fdfd63f0a297a39d39e3d642c3454b2d03ceb2
```

[Plan offline](#plan-two-vms-offline). Expect `infrastructure software benchmark` and `1 'endpoint-1' 2 2.0 1.0`. Repeat host admission and the same CLI command. On exit zero, the printed path ends in `result.json`. Check the guest UUID in `<base_path>/.continuum/state.json` against live inventory after teardown.

Copy the entire invocation directory to private storage. Set `BUNDLE` to the copy and run this from the checkout.

```sh
python3 - "$BUNDLE" <<'PY'
import sys
from pathlib import Path
from modules.benchmarks.result_bundle import load_result_bundle

root = Path(sys.argv[1])
result = load_result_bundle(root)
print(result["outcome"], result["acceptance"], result["counts"])
print(result["workload_cleanup"], result["deployment_teardown"])
image, = result["observed_images"]
print(image["vm_id"], image["manifest_digest"], image["config_digest"])
print((root / "benchmark/workload.stdout").read_bytes())
PY
```

Expect acceptance, VM 1 and both configured digests. The planned, started and completed counts are each one, the exit code is zero and stdout is `b'continuum-ordinary\n'`. Check that workload cleanup and requested deployment teardown succeeded. The [runtime measurement](../../modules/benchmarks/ordinary_workload/runtime.py) uses Docker’s start and finish times.

To try the error path, repeat admission and the run with fresh paths and `argv: [/bin/false]`. The CLI exits one. Read the result path from the error run’s log. Expect `execution_failed`, zero completed, exit code one and failed acceptance. In `<base_path>/.continuum/state.json` the last completed phase is `software`. Check cleanup and teardown independently. If the registry port is busy, check for remaining containers or forwards and verify that the port is free before reuse.

For a new measurement procedure, follow the [module contract](../architecture/software_module_architecture_plan.md#ownership-and-discovery). Use sibling `descriptor.py` and `runtime.py` files under `modules/benchmarks/<name>/`. Match `DESCRIPTOR.name` and `RUNTIME.procedure_id` to the YAML type. The [dispatch fixture](../../tests/unit/test_runtime_dispatch.py) shows how to test the binding. Keep cross-run analysis in the project.

## Resume image classification

Use a new allocation. The development runner calls `continuum.py` three times. It retains the guests after infrastructure and software, then runs the benchmark and requests teardown.

Complete [host setup and admission](smoke_runner_isolation.md#setup-and-verification) first. Use an authorized account with local Docker access, the [pinned Distribution image](../../infrastructure/owned_registry.py) already cached and access to the pinned software sources. Export `CONTINUUM_SMOKE_PYTHON` and `CONTINUUM_SMOKE_BASE_ROOT` as in the host guide. Keep both values for inspection.

1. Copy the three [benchmark experiments](../../configs/experiments/benchmark_smoke/) into one private directory. In a private copy of the [manifest](../../scripts/test/test_manifest.json.example), keep only the three corresponding entries under `experiments`. Set each `experiment` to its absolute private path. Save the file as `manifest.json`.
2. Copy the [retained](../../configs/profiles/environment/local-qemu.yaml) and [teardown](../../configs/profiles/environment/local-qemu-delete-on-exit.yaml) profiles there. Keep the default Ubuntu 20.04 guests. In both profiles set `base_path` to the expanded absolute path of `$CONTINUUM_SMOKE_BASE_ROOT/benchmark_k8s_resume`. Use identical values for `bridge`, `gateway`, an available `registry_port` and the [address blocks](configuration_reference.md#configure-the-qemu-environment). Reserve workload suffixes 2 through 4 and base suffixes 2 and 3. Supply the guest Python pair, `regctl` and `flannel_manifest` under `provider.config.tools`.
3. Copy the [software profile](../../configs/profiles/software/k8s-endpoint-runtime.yaml) as `software.yaml`. Copy only `image_pins` and `flannel_manifest_sha256` from the [pinned profile](../../configs/profiles/software/k8s-observability-endpoint-runtime.yaml) into the matching `k8s-main` config. Set `use.software` to `./software.yaml` in all three experiments. Set `use.environment` to `./local-qemu.yaml` in 01 and 02 and `./local-qemu-delete-on-exit.yaml` in 03.
4. In 03 set `benchmark.config.image_pins` for `publisher` and `subscriber`. Each needs `source_ref` in the form `oci-archive:/absolute/private/image.tar@sha256:<leaf-hex>` and the matching `config_digest`. Use canonical absolute paths to regular files you own. You must also own each archive’s immediate parent directory and set its mode to `0700`. Verify both archives against the [A3 pins](smoke_runner_isolation.md#scenarios-and-retained-results).

Repeat the [offline check](#plan-two-vms-offline) for each private experiment. Expect targets `infrastructure`, `software`, `benchmark` in order with the same three VM specifications and fingerprint. Run the suite only after the [workspace, address and input checks](smoke_runner_isolation.md#scenarios-and-retained-results).

```sh
sh scripts/test/run_smoke_host.sh check-prereqs --suite benchmark_smoke &&
sh scripts/test/run_smoke_host.sh benchmark_k8s_resume --manifest /absolute/private/manifest.json
```

On success use the printed absolute summary path for the audit. Keep the inputs and results in place.

```sh
sh scripts/test/run_smoke_host.sh latest-result-summary benchmark_k8s_resume
sh scripts/test/run_smoke_host.sh release-artifact-audit /absolute/test_results_TIMESTAMP.json
```

Require three passing entries in one summary. Open `results[].invocation_directory` for each entry under `$CONTINUUM_SMOKE_BASE_ROOT/benchmark_k8s_resume-results/`. The first two produce `retained_leg.json` with `guests: intentionally-retained`. The last produces `result.json`.

Check `counts` for 30 images sent, received and processed. Inspect `benchmark/measurement.json` and `benchmark/samples.csv` for exclusions. The historical trim retains 26 of 30 valid publisher round trips. Check `workload_cleanup` and `deployment_teardown` separately. Review the [recorded handoffs](smoke_runner_isolation.md#inspect-a-result), Ansible recaps and live inventory. Verify the three UUIDs are gone and protected domains remain.

On failure stop and preserve the workspace. Check the last successful `deployment_state.json` against `.continuum/state.json` and inspect the [guarded attempts](../architecture/runtime_execution_pipeline.md#continuation-and-cleanup). A failed continuation may retain guests. Leave attempt markers intact.

## Extend the example

The [endpoint benchmark walkthrough](../architecture/software_module_architecture_plan.md#extend-an-endpoint-benchmark) shows how the external program binds to its VM and image, where a new procedure belongs and which tests cover its failure paths. See the [project guides](../README.md) to generate the selected figures and tables from your own results.

## Diagnose a runtime directory refusal

For a QEMU parent or traversal refusal use `namei -l /path/to/runtime` on the actual owner. Check each component with `env -u POSIXLY_CORRECT getfacl -cnp -- /path/to/component`. The user must own the runtime root. Check the [QEMU service ACL](smoke_runner_isolation.md#canonical-multi-host-admission) as well as the mode bits. Use separate VM storage if a private home blocks traversal. Keep source files, personal keys and results outside the VM path. [Worked example](../development/rework_release_handoff.md#provisioning-and-teardown)
