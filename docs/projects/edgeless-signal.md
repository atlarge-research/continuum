# R06 tomato sound classification

[Source](../../projects/edgeless-signal) · [Study contract](../development/reproduction_inventory.md#additional-nominated-workflows) · [Attribution and source identities](../../projects/edgeless-signal/NOTICE.md) · [Development evidence](../development/rework_release_handoff.md#workload-and-serving-evidence)

Edgardo Reinoso Campos’s Edgeless artifact omits the proprietary signal workload. Continuum adapts the workflow to public PlantSounds data, a newly trained model and QEMU with Knative. Keep AWS Lambda, Greengrass, Raspberry Pi and historical model results separate. The data are CC0, the companion source CC BY 4.0 and the serving code MIT. Retain all notices including dependencies and base image. Model and image distribution terms remain open. Publication requires separate review and approval.

## Normal Knative pilot

Run one balanced fixture of 32 tomato sound samples. The [experiment template](../../projects/edgeless-signal/r06-tomato-knative.yaml) supplies the three VMs, 4G emulation, one persistent function replica and one endpoint offering 5 requests/s. The [software profile](../../configs/profiles/software/k8s-knative135.yaml) supplies Kubernetes 1.35, Knative Serving and the endpoint runtime. See the [platform requirements](../guides/configuration_reference.md#br23-knative-development-inputs).

1. Obtain the two matching private OCI archives from an authorized operator or use the [image preparation instructions](#private-image-preparation). Check both archive hashes below with `sha256sum`. Running the experiment does not require retraining.
2. Copy the experiment into a private directory. Replace the two paths starting with `/REPLACE_WITH_PRIVATE_INPUT/` with absolute archive paths. Keep the [OCI syntax](fastcontinuum-2023.md#private-cached-classification-inputs), manifest and config digests.
3. Copy the [Jammy guest profile](../../configs/profiles/environment/local-qemu-22.04.yaml) beside it as `r06-local.yaml`. Under `provider.config` set `delete_on_exit: true`, `netperf: true` and keep `cpu_pin: false`. Set the [local paths, tools, bridge, gateway, registry port and addresses](../guides/configuration_reference.md#configure-the-qemu-environment). Use one host and a fresh workspace.
4. [Plan offline](../guides/developer_walkthrough.md#plan-two-vms-offline), then complete [host admission](../guides/smoke_runner_isolation.md). From the repository root, run the private copy and set `RUN` to the directory containing the printed `result.json`.

```sh
python3 continuum.py "$PRIVATE/r06-tomato-knative.yaml" --output-dir "$RESULTS"
```

| Input | SHA-256 |
| --- | --- |
| Model | `a0b55ad8becec36fa195fa55bcf393fe52bbaf6cde8b6a7b7d5b2146a56b303f` |
| Reference | `94a5c7b0c46fc103e8f72870ecacf38b59bf5c6112da424c2ad09b7d56c52555` |
| Ordered tensors, 128,128 bytes | `d04ae32d5267a214904abef8ee5d6e1d5c37a0f5541cc38861e75ebe7f89cc2c` |
| Function archive (`45d8178`) | `474b89ff9ce0a7c64b7cc4bc0803f0d9f75fc5c64be184d5a007e9f2251b7611` |
| Function leaf | `ab8d1b147c40a0d8501757225bf023f93d16cfacb1705bbeafa574d3b5bae3cf` |
| Function config | `b8c9dac3b79d6e5ffb98847e505061da2b1dfa468e38de504d06648e13111bb0` |
| Publisher archive (`f07bb24`) | `d06c8aa7eb3ea5d61ed8569b7b337c6e54399a3c004b1ca08b911ef911717432` |
| Publisher leaf | `39f4472c4f1ad95314f31030c47ec901050a3ecbb97b444d661af624e31c0d7f` |
| Publisher config | `f94d75c2984e586b731ee9d24b260983df9060d00784bddf22653d3b1d4450d0` |

### Report the result

Run this from the checkout. The [portable reader](../../modules/benchmarks/result_bundle.py) verifies the artifacts. The benchmark already checks ordered identities and offline scores during execution. Compare the archived prediction reference with the [tracked reference](../../applications/signal_classification/references/tomato-v1.json).

```sh
python3 - "$RUN" <<'PY'
import sys
from pathlib import Path
from modules.benchmarks.result_bundle import load_result_bundle
from modules.benchmarks.knative_signal_classification.runtime import references

root = Path(sys.argv[1])
run = load_result_bundle(root)
if (run["procedure_id"] != "knative_signal_classification"
        or not run["acceptance"]["passed"]
        or run["counts"]["requested"] != 32 or run["resolved_inputs"]["frequency_hz"] != 5
        or run["deployment_teardown"]["status"] != "succeeded"):
    raise ValueError("Check the run, cleanup and teardown before reporting")
expected = references()
if (root / run["artifacts"]["references.json"]["path"]).read_bytes() != expected.payload:
    raise ValueError("Different reference predictions")

counts, metrics = run["counts"], run["metrics"]
print("Agreed with reference", counts["reference_agreement"], "/", counts["requested"])
print("Correct dataset labels", counts["dataset_label_correct"], "/", counts["matched"])
print("Mean round trip and service time (ms)",
      metrics["round_trip_ns_mean"] / 1e6, metrics["service_duration_ns_mean"] / 1e6)
for name, value in metrics.items():
    if name.endswith("achieved_rate_hz"):
        print(name, value)
PY
```

Review `publishers.json` for the controller window, `measurements.json` for individual times and `replicas.json` for observed scale. Check the three guest UUIDs against the post-run inventory. Preserve the whole invocation directory.

The development pilot at `29e14ae` on node2 (Xeon Silver 4210R) matched **32/32 reference predictions** and **24/32 dataset labels**. The endpoint achieved 4.51 Hz and the enclosing controller window 3.20 Hz. Mean endpoint round trip was 221.05 ms including network and serving work. Mean time inside the function was 30.12 ms. These results describe the selected fixture. They cannot establish sustained throughput or general accuracy. The older bundle lacks the current kernel resource record. See [retained evidence](../development/rework_release_handoff.md#workload-and-serving-evidence) for training and build limits.

## HTTP protocol and readback

The [function](../../applications/signal_classification/src/knative_function.py) checks references, model, recipe, shape and standard layers before binding. `GET /healthz` reports readiness. `POST /classify` accepts schema 1 with unique `request_id`, frozen `sample_id`, `model_sha256`, `tensor_sha256` and `tensor_base64`. Require exactly 4,004 bytes of little-endian float32 in shape `(1, 1001, 1)` and the selected sample hash. The persistent Keras model runs a CPU forward evaluation per request. Preserve the actual float32 bytes, probability, echoed identities, class and same-process monotonic service interval. Score ≥0.5 means Cut.

Require one decimal Content-Length, `Content-Type: application/json` and no Transfer-Encoding. Request/response caps are 8/4 KiB. Calls serialize and connections close. Invalid requests, inactivity and inference failures return 400, 408 and 500 respectively. The five-second socket timeout cannot interrupt inference. Supervise the complete process.

The [publisher](../../applications/signal_classification/src/knative_publisher.py) verifies all 32 ordered tensors before requests. Keep one in flight with a fresh connection, five-second socket timeout and 30-second absolute Linux main-thread timer. Use `<run_id>:<publisher_id>:<sequence>` with a 32-character lowercase hexadecimal run ID. For all responses require exact request, sample, model, tensor and class agreement. The [protocol](../../applications/signal_classification/src/protocol.py) allows absolute error `1e-6 + 1e-5 * abs(reference)` for individual HTTP scores versus batch predictions. Preserve boundary cases, differences and partial JSONL with HTTP status, bounded headers/body and truncation markers.

Component interfaces in a separately qualified environment follow. Use canonical private paths and an admitted route. Tests use synthetic inputs, inference doubles and loopback HTTP.

```sh
PYTHONHASHSEED=20261107 "$PYTHON" -s -B applications/signal_classification/src/knative_function.py --model "$MODEL" --references "$REFERENCES" --references-sha256 "$REFERENCES_SHA" --recipe projects/edgeless-signal/training_recipe.json --host 127.0.0.1 --port 8080
```

```bash
"$PYTHON" applications/signal_classification/src/knative_publisher.py --route "$ROUTE" --host-header "$HOST_HEADER" --run-id "$RUN_ID" --publisher-id "$PUBLISHER_ID" --references "$REFERENCES" --references-sha256 "$REFERENCES_SHA" --tensors "$FIXTURE_TENSORS" --count 32 --frequency-hz 5
```

Re-extract with the [offline reader](../../modules/benchmarks/knative_signal_classification/measurements.py) and independently pinned references. Verify ordered start, attempt, completion and summary rows, schedule, lag, intervals and accounting. Missing, failed, reordered, duplicate-key or nonfinite evidence earns no completion credit. Report `reference_agreement` separately from `invocation_dataset_label_accuracy`, weighting completed invocations. Repetitions are correlated. Keep endpoint round trips and function durations separate from cross-host timing.

## Reconstruct the fixture

Set `PYTHON` to your Python 3.12 interpreter and work from the repository root. Supply canonical absolute paths to the independently acquired [mirror](https://zenodo.org/records/7796180) ZIP and README and [companion function](https://zenodo.org/records/7612742). The [recipe](../../projects/edgeless-signal/fixture_recipe.json) pins URLs, lengths, hashes and bounds. Set `PRIVATE_CACHE` to an existing directory owned by you with mode `0700`. Choose an unused output name. Keep data, source copies, weights and wheels outside Git.

```sh
CACHE="$PRIVATE_CACHE/run-1"
"$PYTHON" projects/edgeless-signal/fixture.py prepare --archive "$ARCHIVE" --readme "$DATA_README" --code "$CNN_SOURCE" --output "$CACHE"
"$PYTHON" projects/edgeless-signal/fixture.py verify --archive "$ARCHIVE" --readme "$DATA_README" --code "$CNN_SOURCE" --output "$CACHE"
cmp "$CACHE/fixture_manifest.json" projects/edgeless-signal/fixture_manifest.json
cmp "$CACHE/split_manifest.json" projects/edgeless-signal/split_manifest.json
FIXTURE_TENSORS="$CACHE/fixture.f32le"
```

`prepare` treats the training source as data and writes `preparation.json` last. `verify` recomputes the files from the three sources. Exit 0 means success, 1 rejection and 2 argument error. Preserve partial outputs and `failure.json` when present. Retry in a fresh directory. The two `cmp` commands compare the generated selection and partition with the tracked manifests. `fixture.f32le` holds 32 ordered rows of 1,001 little-endian float32 values without a header. Use it with the original references to [prepare the publisher](#private-image-preparation).

- Check all 5,483 entries, CRCs and WAV formats. Only Tomato Dry (0) and Cut (1) enter splits. Use documented plant and per-plant sound IDs. Nonplant recording IDs including zero are outside the split. Reject repeated logical IDs, cross-label tomato plants and duplicate tomato WAV, PCM or tensor bytes.
- For each label, rank plants with at least two sounds by SHA-256 of compact UTF-8 JSON `["r06-tomato-v1",20261107,"fixture",label,plant_id]` with numeric plant ID tie-break. Take two lowest numeric sound IDs from each of the first eight plants, ordered by label, rank and sound. Exclude all other sounds from these plants. Rank remaining plants with domain `validation`. Take `ceil(remaining_count/5)` per label for validation, the rest for training. Keep whole plants together. Sort rows by numeric label, plant and sound. Freeze selection before inference.
- Verify [fixture](../../projects/edgeless-signal/fixture_manifest.json) and [split](../../projects/edgeless-signal/split_manifest.json) against three source hashes and recipe. The 43 Cut and 64 Dry plants yield 2,282 sounds. Account for 32 fixture, 446 excluded, 1,265 training (28 Cut and 44 Dry plants) and 539 validation (7 Cut and 12 Dry plants).
- Convert each 2,046-byte mono 500 kHz PCM16 WAV to ordered float32 `v / 32768`, little-endian, 1,001 frames, matrix shape `(N, 1001, 1)`. No fitted normalization, filtering, resampling, alignment or augmentation. This scaling and split are Continuum choices because the source omits the loader. Verify row IDs, dtypes, shapes and hashes in `matrices.json` for fixture, training and validation `.f32le` and `.u8` labels.

## Stage B training and offline references

The [training recipe](../../projects/edgeless-signal/training_recipe.json) freezes the published six-Conv1D model, Adam, binary crossentropy, 50 epochs, batch size 64 and balanced weights `1265/1750` Dry and `1265/780` Cut. Pass only training data to unchanged `train_model`. Require 1,000 optimizer steps and 50 finite loss/accuracy entries. Keep validation and fixture outside fitting, early stopping, tuning and selection. There is no minimum accuracy gate.

The [wrapper](../../projects/edgeless-signal/train.py) requires a separately reviewed CPU dependency closure, supervised allocation and exact one-fit release. Retained approvals are spent. Check compatible tags, dependency constraints, CPU-only contents, ABI/imports and notices independently.

- `R06CPUWheelLock` must be complete for Python 3.12.16 on Linux/AMD64 with at most 48 wheels and 768 MiB. Bind canonical distributions, exact versions, filenames, lengths, hashes and all dependencies. Include exactly one TensorFlow distribution (`tensorflow` or `tensorflow-cpu`).
- `R06CPUEnvironment` schema 1 needs true `qualified`, `abi_imports_verified` and `cpu_only`, independent `review_sha256`, interpreter path, hash, private prefix and version, lock path and hash, all installed versions and exact origins and hashes of `tensorflow`, `keras`, `numpy`, `sklearn`, `scipy`, `h5py` and `ml_dtypes`. Recheck before and after import.
- Use canonical private files, a fresh job, scrubbed environment, `PYTHONHASHSEED=20261107`, `-s -B` and private 0700 directories for HOME, TMPDIR, XDG_CONFIG_HOME, XDG_CACHE_HOME and KERAS_HOME. Avoid `-I` and `-E` which ignore the seed. Set CPU-only deterministic float32 and one TensorFlow/BLAS thread before imports. Supervise time, affinity, resources, logs and cleanup including native children.
- Point `TRAIN` to the wrapper. After preparation bind `r06-one-fit-and-reference`, `released` and `supervised` true to exact request, source, environment review and allocation review hashes. Use the independent release digest. Preserve failed attempts and consumed slots. Changed inputs, failed prefixes and new allocations need review.

```sh
"$PYTHON" -s -B "$TRAIN" prepare --cache "$CACHE" --code "$CNN_SOURCE" --environment "$CPU_ENV" --output "$JOB"
"$PYTHON" -s -B "$TRAIN" train --job "$JOB" --release "$RELEASE" --release-sha256 "$RELEASE_SHA"
"$PYTHON" -s -B "$TRAIN" predict --job "$JOB" --slot 1 --release "$RELEASE" --release-sha256 "$RELEASE_SHA"
"$PYTHON" -s -B "$TRAIN" predict --job "$JOB" --slot 2 --release "$RELEASE" --release-sha256 "$RELEASE_SHA"
"$PYTHON" -s -B "$TRAIN" finalize --job "$JOB"
```

Require standard-layer `.keras` safe-mode reload with `compile=False`, unchanged architecture, ordered weight hashes and identical float32 fixture outputs. Both fresh predictions must match exactly. Finalize only after three distinct process-start identities on one boot and preserve completion for independent review. This proves repeat inference for one model, leaving retraining reproducibility open.

## Private image preparation

Both roles use the [tracked predictions](../../applications/signal_classification/references/tomato-v1.json). Set `REFERENCES="$PWD/applications/signal_classification/references/tomato-v1.json"` at the canonical repository root. You can prepare the publisher from the checkout and [regenerated tensors](#reconstruct-the-fixture) alone. For the function obtain the matching `model.keras` (`MODEL`), `cpu-lock.json` (`CPU_LOCK`) and wheel directory (`WHEELHOUSE`) from an authorized operator. A new fit can change the weights and predictions. It would require its own pins and separate authorization.

The [builder](../../applications/signal_classification/src/build_image.py) uses admitted local inputs, exclusive output leaves under private parents and printed `expected.json` digests. Preserve source/epoch, allowlisted contexts, notices, expected and observed records, BuildKit metadata, logs and complete verified OCI exports. Apply [image admission](../architecture/runtime_execution_pipeline.md#br23-workload-image-release), the separately reviewed 15 GiB SIGNAL workspace with 2 GiB available headroom and 512 MiB compressed / 3 GiB expanded ceilings.

- [Function recipe](../../applications/signal_classification/src/image_inputs.json) and [Dockerfile](../../applications/signal_classification/src/Dockerfile) bind onefit2, references, recipe, sources, notices and 38 ordered wheels totaling 379,008,377 bytes. Check the complete lock, 320 MiB per input limit, pinned Bookworm CPython 3.12.16, offline binary-only hash-checked installation and `pip check`. Verify actual interpreter, versions and all HTTP outputs separately.
- [Publisher recipe](../../applications/signal_classification/src/publisher_inputs.json) and [Dockerfile](../../applications/signal_classification/src/Dockerfile.publisher) bind eight context files including tensors and references without weights or training imports. Use the matching prepared role.

```sh
"$PYTHON" applications/signal_classification/src/build_image.py prepare --model "$MODEL" --references "$REFERENCES" --lock "$CPU_LOCK" --wheelhouse "$WHEELHOUSE" --output "$PRIVATE_CACHE/signal-inputs"
"$PYTHON" applications/signal_classification/src/build_image.py build --prepared "$PRIVATE_CACHE/signal-inputs" --expected-sha256 "$INPUTS_SHA" --builder-admission "$BUILDER_ADMISSION" --builder-admission-sha256 "$BUILDER_SHA" --output "$PRIVATE_CACHE/signal-build" --timeout-seconds 1800
```

```bash
"$PYTHON" applications/signal_classification/src/build_image.py prepare-publisher --references "$REFERENCES" --tensors "$FIXTURE_TENSORS" --output "$PRIVATE_CACHE/signal-publisher-inputs"
"$PYTHON" applications/signal_classification/src/build_image.py build --prepared "$PRIVATE_CACHE/signal-publisher-inputs" --expected-sha256 "$PUBLISHER_INPUTS_SHA" --builder-admission "$BUILDER_ADMISSION" --builder-admission-sha256 "$BUILDER_SHA" --output "$PRIVATE_CACHE/signal-publisher-build" --timeout-seconds 900
```
