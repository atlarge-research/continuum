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

For regression tests and linting, install [development dependencies](../../requirements-dev.txt) with `python3 -m pip install -r requirements-dev.txt`. This includes the controller packages. See [offline testing](operational_testing_strategy.md).

## Plan two VMs offline

Inspect the [template](../../configs/experiments/template.yaml) without contacting a host or creating VMs. The resolver combines the experiment with its [environment](../../configs/profiles/environment/local-qemu.yaml) and [software](../../configs/profiles/software/k8s-endpoint-runtime.yaml) profiles. Use the same CLI for private configurations. With `--plan` it validates the input, resolves the requested phases and displays the VM specifications and resume fingerprint. It creates no invocation or result files. Use it separately from `--output-dir` and runner handoffs. The selected software includes the Kubernetes and Flannel pins. Supply operator paths before a live run. For a first launch use the [one-guest setup](#run-one-qemu-guest) below.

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

To edit all three templates together, copy the experiment and the [environment](../../configs/profiles/environment/template.yaml) and [software](../../configs/profiles/software/template.yaml) templates into a private directory as `experiment.yaml`, `environment.yaml` and `software.yaml`. Under `use`, set `environment: ./environment.yaml` and `software: ./software.yaml`. A bare `template` can select the experiment itself. The separate software template illustrates the syntax for offline planning. It omits image pins and uses `orchestrator-main` as its module ID, so the fingerprint changes even with the same VMs. The [four-guest monitoring example](../../configs/experiments/parity/qemu_k8s_nobench/09_kubernetes_nobench.yaml) includes the extra worker needed for observability.

Planning does not check live capacity, runtime support or availability of pinned artifacts. A live run requires [host admission](smoke_runner_isolation.md). See the [YAML reference](configuration_reference.md) for phase and module requirements.

## Run one QEMU guest

Use an authorized Ubuntu 22.04 host with [normal-user setup](smoke_runner_isolation.md#setup-and-verification), including [collection installation](smoke_runner_isolation.md#install-the-ansible-collections) in the controller environment. Use the [pinned guest Python archive and manifest](smoke_runner_isolation.md#bundle-identity) from the operator or [rebuild them offline](smoke_runner_isolation.md#rebuild-from-local-inputs). Verify both files before launch.

Keep these three files together in a private directory outside the checkout. Use a separate runtime directory with a path libvirt can traverse.

1. Copy the [one-VM example](../../configs/experiments/smoke/infra_one_vm.yaml) to `experiment.yaml`. Set `use.environment` to `./environment.yaml` and `use.software` to `./software.yaml`.
2. Copy the [QEMU profile](../../configs/profiles/environment/local-qemu.yaml) to `environment.yaml`. Update the fields shown below under `provider.config`. Keep the other fields.
3. Copy the [empty software profile](../../configs/profiles/software/none.yaml) to `software.yaml`.

Replace the example network with your [allocation](configuration_reference.md#configure-the-qemu-environment). Use canonical absolute paths to the empty runtime directory and the two verified files.

```yaml
base_path: /path/to/runtime
guest_release: "22.04"
delete_on_exit: true
bridge: br0
gateway: "192.168.0.1"
ip:
  prefix: "192.168"
  middle: 100
  middle_base: 90
tools:
  guest_python_bundle: /path/to/guest-python.tar.gz
  guest_python_manifest: /path/to/guest-python.json
```

Reserve `<prefix>.<middle>.2` for the guest and `<prefix>.<middle_base>.2` for its base. Here these are `192.168.100.2` and `192.168.90.2`. Both must be free, on the bridge subnet and in the same `/16` as the gateway. Use the bridge’s own address or its default route’s gateway.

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
2. In `environment.yaml` set `provider.config.tools.regctl` to the absolute path of the Linux/amd64 [regctl v0.11.6 binary](https://github.com/regclient/regclient/releases/download/v0.11.6/regctl-linux-amd64). Compare its `sha256sum` with [`REGCTL_SHA256`](../../infrastructure/pinned_image_registry.py). The coordinator needs anonymous TLS access to Docker Hub, the [pinned Distribution image](../../infrastructure/owned_registry.py) in its local Docker cache and an available [registry port](configuration_reference.md#configure-the-qemu-environment).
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

Keep the same checkout revision, account, SSH keys, host, runtime and private results root through three CLI invocations. Each creates its own result directory. Use a fresh allocation and complete [host setup and admission](smoke_runner_isolation.md#setup-and-verification), including local Docker access, the [pinned registry image](../../infrastructure/owned_registry.py) and the software sources.

1. Copy the three [experiment files](../../configs/experiments/benchmark_smoke/) to a private directory. Keep their names and requested phases.
2. Copy the [retained](../../configs/profiles/environment/local-qemu.yaml) and [teardown](../../configs/profiles/environment/local-qemu-delete-on-exit.yaml) profiles there. Keep the default Ubuntu 20.04 guests. Set the same absolute `base_path`, `bridge`, `gateway`, free `registry_port` and [address blocks](configuration_reference.md#configure-the-qemu-environment) in both. Reserve workload suffixes 2 through 4 and base suffixes 2 and 3. Under `provider.config.tools`, supply the [guest Python pair](smoke_runner_isolation.md#bundle-identity), [verified `regctl`](#run-an-external-program) and `flannel_manifest`. Before 01, save [Flannel v0.28.0](https://github.com/flannel-io/flannel/releases/download/v0.28.0/kube-flannel.yml) or use an operator copy. Run `sha256sum /path/to/kube-flannel.yml` and compare it with the `flannel_manifest_sha256` in the software profile from step 3. Use the verified file’s absolute path.
3. Copy the [pinned software profile](../../configs/profiles/software/k8s-endpoint-runtime.yaml) unchanged to `software.yaml`. Set `use.software` to `./software.yaml` in all three experiments. Set `use.environment` to `./local-qemu.yaml` in 01 and 02 and `./local-qemu-delete-on-exit.yaml` in 03.
4. In [03](../../configs/experiments/benchmark_smoke/03_application_k8s_image_classification.yaml), replace the two `/REPLACE_WITH_PRIVATE_INPUT/` paths under `benchmark.config.image_pins`. Use canonical absolute paths to the matching Linux/amd64 [MQTT exports](../applications/image_classification.md#build-and-verify). You must own each file and its immediate parent directory. Set each parent to mode `0700`. Keep the selected manifest and config digests for the operational suite. With your own compatible images, use the ordinary CLI and set both digests per role from your build.

[Plan each file](#plan-two-vms-offline). Expect phases `infrastructure`, `software` and `benchmark` in order with the same fingerprint. Each plan has two cloud VMs with four vCPUs and 4 GiB each and one endpoint with one vCPU and 1 GiB. Keep a single fresh `results` path outside the VM workspace. After the [allocation checks](smoke_runner_isolation.md#canonical-multi-host-admission), start the infrastructure.

```sh
inputs=/absolute/private/inputs
results=/absolute/private/results
python3 continuum.py "$inputs/01_infra_k8s_three_vm.yaml" --output-dir "$results"
```

Before proceeding after 01 and 02, require exit zero and open the printed `retained_leg.json`. Check the completed phase, `guests: intentionally-retained` and `temporary_resource_cleanup: verified`. Match its sibling `deployment_state.json` and `experiment_lock.json` to the current `state.json` and `experiment_lock.json` under `<base_path>/.continuum/`. Check the live guest names, UUIDs and addresses. Keep the same deployment ID through both phases. Each invocation has its own run ID and lock.

After `infrastructure`, install Kubernetes and the endpoint software.

```sh
python3 continuum.py "$inputs/02_software_k8s_three_vm.yaml" --output-dir "$results"
```

After `software`, run the benchmark. Leave all earlier results in place so the CLI can find the matching software receipt.

```sh
python3 continuum.py "$inputs/03_application_k8s_image_classification.yaml" --output-dir "$results"
```

Require exit zero and check the printed `result.json`. Expect 30 images sent, processed and received. Inspect `benchmark/measurement.json` and `benchmark/samples.csv` for exclusions. Check `workload_cleanup` and `deployment_teardown` separately. Verify all three UUIDs are gone and protected domains remain.

On failure stop and preserve the workspace. Check the last successful state and [attempt markers](../architecture/runtime_execution_pipeline.md#continuation-and-cleanup). A failed continuation may retain guests. Leave the markers intact. For the separate development suite, use the [runner manifest and selected MQTT pins](smoke_runner_isolation.md#scenarios-and-retained-results).

## Extend the example

The [endpoint benchmark walkthrough](../architecture/software_module_architecture_plan.md#extend-an-endpoint-benchmark) shows how the external program binds to its VM and image, where a new procedure belongs and which tests cover its failure paths. See the [project guides](../README.md) to generate the selected figures and tables from your own results.

## Diagnose a runtime directory refusal

For a QEMU parent or traversal refusal use `namei -l /path/to/runtime` on the actual owner. Check each component with `env -u POSIXLY_CORRECT getfacl -cnp -- /path/to/component`. The user must own the runtime root. Check the [QEMU service ACL](smoke_runner_isolation.md#canonical-multi-host-admission) as well as the mode bits. Use separate VM storage if a private home blocks traversal. Keep source files, personal keys and results outside the VM path. [Worked example](../development/rework_release_handoff.md#provisioning-and-teardown)
