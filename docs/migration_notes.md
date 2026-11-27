# YAML Migration Notes

The [rework plan](rework_kickoff.md) sets the agreed clean cut and selected release scope. Legacy inputs are preserved pending exact removal approval. The registry terminology hard cut is implemented as `run.registry_refresh: missing|all`, default `missing`, without aliases. [Normal-user commands](smoke_runner_isolation.md)

This note covers the hard-cut migration from legacy config paths to the canonical YAML model.

## Scope

Runtime input-format support is separate from module-set release support. Exact release-supported combinations are tracked in `docs/release_certification_matrix.md`.

Supported runtime input formats:

- `.yaml`
- `.yml`

Removed runtime input formats:

- `.cfg`
- `.ts`

The CLI now fails fast on legacy input formats instead of projecting them into the active runtime.

## File Layout Migration

Old model:

- one legacy `.cfg` file with mixed sections

New model:

1. one `ContinuumExperiment`
2. one `ContinuumEnvironment`
3. one `ContinuumSoftware`

Example:

```yaml
schema_version: 1
kind: ContinuumExperiment

use:
  environment: local-qemu
  software: k8s-endpoint-runtime
```

## Removed Legacy Paths

### 1. `workload` -> `benchmark.pipeline`

Removed:

```yaml
workload:
  name: image_classification
  config: {}
```

Replacement:

```yaml
benchmark:
  pipeline:
    - id: classify
      type: image_classification
      assign_to: { match: { cluster: cloud-1 } }
      tags: { benchmark.role: classify }
      config:
        frequency: 2
        duration: 120
        applications_per_worker: 2
        application_worker_cpu: 0.5
        application_worker_memory: 1.0
        application_endpoint_cpu: 0.5
        application_endpoint_memory: 1.0
```

Important rules:

- `benchmark` must be present when `run.targets` includes `application`
- `benchmark` must be omitted otherwise
- stage ids must be unique
- benchmark-owned tags must stay namespaced, for example `benchmark.role`

### 2. `software.orchestrator` / `software.addons` -> `software.modules[]`

Removed:

- split orchestrator/addon runtime shape

Replacement:

```yaml
software:
  modules:
    - id: k8s-main
      type: kubernetes
      assign_to: { match: { cluster: cloud-1 } }
      config:
        kube_version: "v1.27.0"
        cache_worker: false
    - id: endpoint-runtime
      type: endpoint_runtime
      assign_to: { match: { cluster: endpoint-1 } }
      config: {}
```

Important rules:

- module ids must be unique
- module placement and its exhaustive authorization envelope are explicit through exactly one of `assign_to.match` or software-only `assign_to.any_of`; each clause is an exact-match AND and `any_of` is their set union
- module roles and topology may partition or validate the resolved envelope but may not expand it
- benchmark-stage placement remains match-only
- module-local `config` is required even when empty

### 3. Removed image_prefetch settings -> `run.registry_refresh`

Removed:

```yaml
infrastructure:
  image_prefetch: on
# Also removed from the run domain:
run:
  image_prefetch: "on"
```

Replacement:

```yaml
run:
  registry_refresh: all
```

Allowed values:

- `missing` (default): refresh only missing/invalid required registry images.
- `all`: refresh every required registry image.

The semantic migration is old off → missing and old on → all. This is operator guidance, not an automatic conversion or compatibility path: old keys are rejected, even alongside the new key, and off/on/boolean values are invalid for registry_refresh. Both infrastructure-level spellings are rejected. Old-format normalized locks are not replayable; regenerate locks from current experiment inputs. Priming the registry cache and preloading guests remain separate actions.

### 4. Legacy benchmark sizing helper surface

Removed runtime helper concepts:

- `workload_*`
- ad hoc benchmark wrappers such as `applications_per_worker`, `worker_cpu_cores`, `worker_memory_gb`, `endpoint_cpu_cores`, `endpoint_memory_gb`

Replacement:

- canonical benchmark stage config fields under `benchmark.pipeline[].config`
- generic runtime reads through `config_access.benchmark_param*`

Examples:

- old `duration_s` fallback: removed
- canonical key: `duration`
- worker sizing keys:
  - `application_worker_cpu`
  - `application_worker_memory`
- endpoint sizing keys:
  - `application_endpoint_cpu`
  - `application_endpoint_memory`

### 5. Addon/orchestrator boolean wrappers

Removed:

- `openfaas_enabled`
- `observability_enabled`
- `endpoint_runtime_enabled`
- `orchestrator_is`

Replacement:

- `has_addon(config, "<addon>")`
- `orchestrator_name(config) == "<type>"`

## Fail-Fast Behavior to Expect

The YAML path is intentionally strict. Common migration failures now stop immediately:

- legacy `workload` key present
- `benchmark` present without `application` target
- `application` target present without `benchmark.pipeline`
- duplicate cluster/module/stage ids
- missing `software.modules[*].config`
- unknown benchmark config keys for known stage types
- unsupported provider/module/network override keys
- `endpoint_runtime` declared but assigned away from endpoint resources

## Practical Migration Pattern

1. Split the old config into experiment, environment, and software concerns.
2. Move provider defaults into the environment profile.
3. Move orchestrator and addon intent into `software.modules[]`.
4. Replace `workload` with `benchmark.pipeline`.
5. Replace legacy benchmark sizing names with canonical stage config keys.
6. Validate with a YAML experiment under `configs/experiments/`.

## Verified Example Baseline

The repository examples under `configs/experiments/` are regression-tested against the active parser. Start from one of those when migrating.

## Legacy Configuration Backlog

The table records migration options at the T10 baseline, when the `configuration/` tree contained 259 legacy `.cfg` files. Use the agreed case and removal inventories for the current dispositions, including converter retirement. [Selected cases](reproduction_inventory.md#br23-projects-and-case-manifest) · [Removal inventory](configuration_inventory.md#preserved-evidence-and-refresh-requirement)

| Legacy Surface | Current YAML / Disposition | Next Action |
| --- | --- | --- |
| `configuration/tests/qemu/` | Old-main QEMU parity rows `P-QEMU-01` through `P-QEMU-10` have explicit YAML equivalents under `configs/experiments/parity/` and release status in `docs/release_certification_matrix.md`. | Maintain the certified parity YAML and evidence docs; rerun affected wrapper evidence before broadening or changing any certified QEMU claim. |
| [configuration/tests/gcp/](https://github.com/atlarge-research/continuum/tree/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/gcp) and [configuration/tests/aws/](https://github.com/atlarge-research/continuum/tree/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/aws) | Historical only for M1. No provider YAML environment profiles, credential/cost docs, or cloud-backed evidence are present. | Decide per provider row whether to port, preserve as historical, or deprecate. Any certification needs provider-specific YAML profiles plus cloud prerequisites and evidence. |
| Root examples and legacy networking sweeps | The former cellular and network-validation CFGs are archived. Representative local examples, the dedicated network-validation suite and the selected replay and translation cases use YAML. The broader latency-variation sweep has historical provenance. | Follow the [reproduction inventory](reproduction_inventory.md) for the original inputs and selected cases. The [testing strategy](operational_testing_strategy.md) records the maintained netperf workflow and evidence requirements. |
| [Historical Columbo per-call input](https://github.com/atlarge-research/continuum/blob/1f1980e1e0b4d5828059f646d768edaaaa611525/configuration/experiment_control/microbenchmark/qemu/deployment/call_1.cfg) | The local QEMU kubecontrol and `empty` Columbo slice uses the [canonical per-call YAML](../configs/experiments/parity/qemu_kubecontrol_empty/01_kubecontrol_empty_call.yaml). Git history preserves the original input, wider sweeps and their three scripts. | Follow the [reproduction inventory](reproduction_inventory.md) for the maintained Columbo case and the evidence required for wider deployment modes and sweeps. |
| `configuration/experiment_kata/` | The historical `M2-QEMU-KUBE-KATA-EMPTY` evidence covers the local Kata-QEMU and overlayfs startup slice. Configurations outside the selected runtime/workload matrix are archived. Selected startup, memory and CPU inputs remain in the tree while their maintained cases are qualified. | See the [reproduction inventory](reproduction_inventory.md) for the original input tree and current evidence gates. |
| `configuration/experiment_endpoint_scaling/`, `configuration/experiment_large_deployments/`, `configuration/experiment_provider/`, [historical serverless inputs](https://github.com/atlarge-research/continuum/tree/862b42139564b959596f762fe848b57ddd124c9e/configuration/experiment_serverless), and [configuration/observability/](https://github.com/atlarge-research/continuum/tree/862b42139564b959596f762fe848b57ddd124c9e/configuration/observability) | Some underlying modules have certified narrow YAML rows, but these legacy experiment families are not individually release-supported. | Group by intended public surface before porting. Either add scoped YAML examples and evidence for selected scenarios or record historical/deprecation disposition. |
| [configuration/kube_opencraft/](https://github.com/atlarge-research/continuum/tree/862b42139564b959596f762fe848b57ddd124c9e/configuration/kube_opencraft) and `configuration/model/` | Research/demo artifacts only; no active YAML support claim. | Preserve as historical unless maintainers nominate a concrete release scenario with schema, config, and evidence requirements. |
| Legacy CFG converter | The retired converter emitted obsolete topology, workload and software fields. Its [original source](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/scripts/migrate_cfg_to_yaml.py) remains in Git history. | Start with the [canonical experiment template](../configs/experiments/template.yaml) and select the environment and software profiles for the case. Use the [current configuration contract](configuration_restructuring_design.md#71-br23-configuration-and-module-cutover) and the same resolver that the normal CLI uses. |
