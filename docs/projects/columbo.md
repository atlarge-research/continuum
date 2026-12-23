# R03 Columbo control-plane trace

[Source](../../projects/columbo) · [Case and timing definitions](../../projects/columbo/cases.json) · [Required scope](../development/reproduction_inventory.md#br23-projects-and-case-manifest) · [Strict development results](../development/rework_release_handoff.md#columbo-and-kata)

Reproduce the [archived `call_1`](https://github.com/atlarge-research/continuum/blob/1f1980e1e0b4d5828059f646d768edaaaa611525/configuration/experiment_control/microbenchmark/qemu/deployment/call_1.cfg) slice of *Columbo: A Reasoning Framework for Kubernetes' Configuration Space* (ICPE 2025). Measure when the controller, scheduler, kubelet and application reach the selected points for one successful deployment attempt. This case covers a single Job with an already cached worker image. It cannot characterize wider parameter sweeps.

## Normal CLI trace collection

1. Obtain the [R03 inputs](columbo_on_continuum.md#provenance-and-retrieval) from an authorized source. The [software template](../../configs/profiles/software/kubecontrol.yaml) pins the prepared node archive, manifest, four component images and three stock images. The [experiment](../../configs/experiments/parity/qemu_kubecontrol_empty/01_kubecontrol_empty_call.yaml) pins the recovered Alpine shell worker. The [Python recipe](../../application/empty/src) produces different bytes.
2. Follow [host setup](../guides/smoke_runner_isolation.md) with capacity for two Jammy guests, each with eight pinned vCPUs at full quota and 32 GiB, plus base and host overhead. Start with an empty private cache. Under `~/.continuum/configs/profiles/` copy [local QEMU](../../configs/profiles/environment/local-qemu-cpupin-delete-on-exit.yaml) to `environment/columbo-r03-local.yaml`. Set `guest_release: "22.04"`, an exclusive QEMU workspace accessible to the virtualization service, bridge, placement, addresses and registry port. Set the four [tool paths](../guides/configuration_reference.md) under `provider.config.tools` for `guest_python_bundle`, `guest_python_manifest`, `regctl` and `flannel_manifest`. Keep CPU pinning and teardown enabled and Netperf and emulation disabled.
3. Copy the software template to `software/columbo-r03-local.yaml` in the same profile tree. Replace the six local paths under `/INPUT` with the actual absolute paths, keeping the `oci-archive:` prefix and digests. The two profiles share a name and belong in [separate directories](../guides/configuration_reference.md#file-model). A file beside the experiment would shadow both.
4. From the checkout root run all three phases with a separate owner-only output directory. The [collector](../../modules/benchmarks/empty/runtime.py) verifies the cached image and submits a scheduler-managed Job with worker affinity, no retries and requests of 50m CPU and 500 MiB. The workload sleeps 30 seconds after printing its marker.

```sh
python3 continuum.py configs/experiments/parity/qemu_kubecontrol_empty/01_kubecontrol_empty_call.yaml --output-dir /absolute/private/columbo-results
```

Read `result.json` in the invocation directory. Check `procedure_id: empty`, acceptance, workload cleanup and deployment teardown. Keep the whole directory on failure. A successful trace includes `benchmark/timings.csv` with one row and `benchmark/annotated.json` with the underlying events, uncertainty and links to the raw records.

## Explicit offline analysis

To regenerate the annotation use the canonical invocation directory and the manifest digest from the trusted run receipt. The [project CLI](../../projects/columbo/analysis.py) checks the manifest and its inputs and writes JSON to standard output. Run this from the checkout root with `RUN` set to the absolute directory containing `result.json`.

```sh
MANIFEST_SHA256=$(python3 - "$RUN" <<'PY'
import sys
from pathlib import Path
from modules.benchmarks.result_bundle import load_result_bundle

run = load_result_bundle(Path(sys.argv[1]))
if (run["procedure_id"] != "empty" or not run["acceptance"]["passed"]
        or run["deployment_teardown"]["status"] != "succeeded"):
    raise ValueError("Check the run, cleanup and teardown before reporting")
print(run["artifacts"]["manifest.json"]["sha256"].removeprefix("sha256:"))
PY
) && python3 projects/columbo/analysis.py --manifest "$RUN/benchmark/manifest.json" --sha256 "$MANIFEST_SHA256"
```

Exit 0 and `analysis_complete: true` mean the [reader](../../modules/benchmarks/empty/analysis.py) found the six events and their bounds. On exit 1 inspect `holds` if JSON was emitted. Bad inputs can fail before output. `qualified` stays false because offline analysis alone cannot establish the run’s provenance or cleanup.

### Follow the selected attempt

The trace follows the Job UID through creation, Pod UID, queue, sync and the actual container. Distinct attempts stay separate. An ambiguous chain cannot supply a missing event. The following example comes from the development run at `ca46e11` on node3 (20 physical cores). It used the two Jammy guests above. These are elapsed milliseconds since the apply origin, rounded from the CSV seconds and the annotation’s `elapsed_lower_ns` and `elapsed_upper_ns`.

| Event | Observation | Midpoint (ms) | Bounds (ms) |
| --- | --- | ---: | ---: |
| `0028` | Job controller reaches `manageJob` | 398.35 | 394.84–401.86 |
| `0277` | Controller enters `CreatePodsWithGenerateName` before validation | 400.75 | 397.37–404.14 |
| `0124` | Scheduler starts queue insertion | 437.67 | 434.29–441.05 |
| `0500` | Kubelet starts processing the Pod in `SyncPod` | 463.08 | 459.39–466.76 |
| `0514` | After sandbox handling, before container creation | 957.49 | 954.36–960.62 |
| Application | Worker prints its marker | 1,104.90 | 1,101.63–1,108.17 |

### Interpreting the bounds

Each midpoint estimates elapsed time from the same origin. On a watched clock the reader uses raw event order. Across clocks it requires ordered, disjoint bounds from the clock observations. Overlap between the first two intervals is possible because both events ran on the same clock. A marker alone says nothing about readiness or completion. Check holds for missing coverage, a clock step or truncated inputs before interpreting a partial trace.

## Correlated instrumentation derivative

The recovered Kubernetes revision is `1b4ffff113e941f5197a7161b86e04f85ce40795`. The [R03 patch](../../projects/columbo/instrumentation/r03-correlated-v1.patch) adds correlation records beside the original observations. Apply it without fuzz to the recovered tree and use the pinned build inputs (Go 1.20.3). The prepared derivative is distinct from stock Kubernetes and the historical binary override. The [build record](columbo_on_continuum.md#provenance-and-retrieval) gives source, patch and artifact locators.

### R04 correlated successor

Apply the [33,336-byte successor](../../projects/columbo/instrumentation/r04-correlated-v1.patch) after R03. Its SHA-256 is `bc36a71cd539ce07e1e6622d1d4e78c1427940355c35d6c49c1ce591594b2bc1`. It adds seven producers including API priority and fairness. Bind `0401` to the measured Job create, command, request, PID, response UID and resource version. Keep `v1.27.0-16+1b4ffff113e941.r04corr1` distinct. See [R04 timing and CSV limits](kube_kata_on_continuum.md#r04-csv-qualification).

## Portable artifact preparation

For existing exports follow the [operator handoff](columbo_on_continuum.md#provenance-and-retrieval). To prepare new inputs use the [packager](../../projects/columbo/artifacts.py) at the admitted build location. The audit binds binary file identities including device and inode. Copying the source tree changes those identities. Transfer the prepared files to the operator.

From the repository root set `audit` and `acceptance` to the two receipt paths and obtain their SHA-256 pins independently. Set `source_root` to the canonical build root and `node_output` and `image_output` to fresh absolute paths under a private parent. For the image contexts, `base_inputs` names a JSON file with entries for `runner`, `proxy` and `setcap`. For each entry set `source_ref` to [the specified repository](../../projects/columbo/artifacts.py) with its digest. Supply `config_digest`, `platform: linux/amd64` and `proof_sha256`.

```python
from pathlib import Path
import json
from projects.columbo import artifacts

budget = artifacts.Budget()
candidate = artifacts.load_candidate(audit, audit_sha256, acceptance, acceptance_sha256, budget)
node = artifacts.prepare_node_archive(candidate, source_root, node_output, budget)
bases = json.loads(Path(base_inputs).read_bytes())
images = artifacts.prepare_image_contexts(candidate, source_root, bases, image_output, budget)
```

Wait for successful return before using an output. A late failure can leave `expected.json` behind. The node package includes six binaries, patched source and notices. The four component contexts still need an authorized build, verified OCI exports and the API server’s `cap_net_bind_service=+ep` capability. Preserve the receipts. Packing conveys no publication authority.
