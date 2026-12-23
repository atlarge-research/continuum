# Image classification

[Source](../../application/image_classification) · [Placement and resources](../guides/configuration_reference.md#image-classification) · [Knative profiles](../guides/configuration_reference.md#br23-knative-development-inputs) · [Cached pins](../projects/fastcontinuum-2023.md#private-cached-classification-inputs) · [Development results](../development/rework_release_handoff.md#workload-and-serving-evidence)

Use the licensed 60-image flower fixture with MobileNetV1 1.0/224. Choose MQTT offload, local combined or Knative HTTP and record the input set, backend, source revision, exact image identities and timing boundaries. Prior ImageNet and OpenFaaS results cover their historical bytes only. Use immutable leaf/config pins and the [image release contract](../architecture/runtime_execution_pipeline.md#br23-workload-image-release). Development builds and pilots leave scientific, frozen and distribution gates open.

## Runtime behavior

- **MQTT.** The paced publisher traverses unsorted JPEGs. The subscriber’s main process owns the Paho client and queue. A network thread handles arrivals and a `multiprocessing.Pool` runs `CPU_THREADS` worker processes with LiteRT `num_threads=1`. Preserve framing, topics, QoS, numeric connection logs and the original timing payload. Check expected and observed group counts and process limits. [FAST metrics](../projects/fastcontinuum-2023.md#metrics-and-limits) explain marginal timing, queue and clock limits.
- **Local combined.** One generator and one processing child use `CPU_THREADS`, integer `FREQUENCY` and `DURATION` (default 300 seconds). Keep unsorted traversal and one interpreter allocation per run. Require FIFO sentinel, exact processed count and both child exits. On error or timeout attempt cleanup of both. Each `LOCAL_RESULT` binds sequence, filename, indexed predictions and three `time.time_ns()` stamps on one guest. Reject backward observations. Processing starts at queue receipt and includes preprocessing, inference and top-five logging. Latency starts at generation before image loading and ends at the same completion point. This telemetry changes the historical protocol.
- **Knative.** Use `knative_image_classification` with 1–2 workers, 1–8 endpoints, minimum scale one and maximum 1–5. Verify the actual Ready, pending and terminating replicas. Prepare every endpoint before sequential starts under a group deadline. Require identity-matched completion from each. The [R06 signal workflow](../projects/edgeless-signal.md#normal-knative-pilot) has a different model lifecycle and fixed scale.

### HTTP protocol

The [function](../../application/image_classification/src/knative_function.py) checks fixture, model and 1,001 indexed labels including background zero before readiness. Startup allocates and discards a validation interpreter without inference. Health probes perform no inference. Use the corrected `305dec5` protocol. For each serialized request construct a new LiteRT interpreter and allocate tensors from cached verified model bytes. The earlier `612b790` warm function reused an interpreter. Neither establishes cold caches or historical numerical equivalence.

The [publisher](../../application/image_classification/src/knative_publisher.py) cycles manifest order with one request in flight per endpoint and a fresh connection per invocation. The [protocol](../../application/image_classification/src/knative_protocol.py) binds run, publisher, sequence, sample, input set, manifest and JPEG hash. Check strict JSON, base64, dimensions and byte caps. Require exact request and model identities and five indexed predictions in 0–1,000 before counting completion. Changes to the tracked manifest require review of its adapter hash.

The monotonic function service interval spans bounded decoding through result construction, including label decoding, interpreter setup, preprocessing and inference. Socket wait and startup checks precede it. Keep monotonic publisher round trips, actual starts, schedule lag, endpoint and controller rates distinct. Slow responses reduce achieved frequency. Use five-second socket operations and the dedicated Linux main thread’s exclusive SIGALRM timer for the 30-second absolute request deadline. Supervise the complete process and preserve JSONL, stderr and exit status. TLS requires separate integration review.

The component commands below use the prepared context root for `--images-root` so manifest `src/images/` paths resolve. Use an admitted ingress and ready Service Host header in a deployment. The HTTP images run from `/function/src/` and bake in the asset paths. The function defaults to one inference thread.

```bash
PORT=8080 python3 -m application.image_classification.src.knative_function --model /private/function/model.tflite --labels /private/function/labels.txt --manifest /private/function/classification-inputs.json --threads 1
python3 -m application.image_classification.src.knative_publisher --route http://admitted-ingress/classify --host-header admitted-service.example --run-id RUN_ID --publisher-id ENDPOINT_ID --manifest /private/publisher/context/src/classification-inputs.json --images-root /private/publisher/context --count 150 --frequency-hz 5
```

## Exact model and internal fixture provenance

Use the [selection manifest](../../application/image_classification/src/assets/inputs.json). The flower archive SHA-256 is `4c54ace7911aaffe13a365c34f650e71dd5bf1be0a58b464e5a7183e3e595d9c`. Preserve the lexically first twelve JPEGs in each of five categories unchanged as `flower_<category>_<rank>.JPEG`. The [flower notice](../../application/image_classification/src/assets/flower60.NOTICE.txt) retains the CC-BY-2.0 declaration and all sixty attribution lines. Keep JPEGs, weights and private caches outside Git.

`model.tflite` SHA-256 is `a6e60eb9b50ca82aedbe12f1340b3bfbc57d1e771b71d2f98bfed3cd01e339f9`. It is member `./mobilenet_v1_1.0_224.tflite` of the February 2018 archive, SHA-256 `1ccb74dbd9c5f7aea879120614e91617db9534bdfaa53dfea54b7c14162e126b`. Acquire and verify both archive and member hashes before preparation. [TensorFlow model archive](https://storage.googleapis.com/download.tensorflow.org/models/mobilenet_v1_2018_02_22/mobilenet_v1_1.0_224.tgz)

`labels.txt` SHA-256 is `0b3bf061c4308369f2bba235681459528ea80dbb97c8abd697d2d1ff07dfbc98`. It is member `mobilenet_v1_1.0_224/labels.txt` of the frozen archive, SHA-256 `366a2d53008df0d2a82b375e2020bbc57e43bbe19971370e47b7f74ea0aaab91`. Verify both archive and member hashes. [TensorFlow label archive](https://storage.googleapis.com/download.tensorflow.org/models/mobilenet_v1_1.0_224_frozen.tgz)

The [model/label notice](../../application/image_classification/src/assets/model-labels.NOTICE.txt) and versioned binding in [inputs.json](../../application/image_classification/src/assets/inputs.json) package the complete recovered Google/AOSP Apache text and release statement, Arm MIT license and exact label sidecar, and Princeton WordNet 3.0 license. The Google/AOSP statement names the February 2018 archive and licenses its distinct converted asset. It corroborates release provenance without establishing byte equality or a blanket original-archive grant. The exact-byte Arm label attribution retains SPDX `LicenseConcluded: NOASSERTION`. All 1000 ordered noun expressions match WordNet 3.0 through the pinned ImageNet synset ordering, whose TensorFlow source provenance is recorded separately. Both original TensorFlow archives contain no LICENSE or NOTICE member. These source identities and recovered notices leave underlying training-data rights and complete downstream rights coverage separately reviewable. Publication and distribution require separate authorization.

## Prepare private inputs

Use [the build helper](../../application/image_classification/src/build_image.py) with a canonical wheelhouse and fresh output leaves under an existing canonical parent. All roles pin a single CPython 3.12 Bookworm Linux/AMD64 base. Direct dependencies are in `requirements.in` and complete hashed closures in `requirements.txt`. MQTT uses Paho MQTT 2.2.0 callback API v2 and MQTT v3.1.1. Subscriber uses LiteRT 2.3.0, NumPy 2.5.4 and Pillow 13.0.0. Combined uses the same wheel set. The HTTP function uses the subscriber lock and the HTTP publisher requires the wheelhouse argument but consumes no wheels.

On Linux/AMD64 with Python 3.12, download the shared wheel set into a fresh private directory. The subscriber lock covers the other roles. Run the prepare command for each role you need from the repository root.

```bash
mkdir -m 700 /private/wheels
python3 -m pip download --only-binary=:all: --require-hashes --dest /private/wheels -r application/image_classification/src/subscriber/src/requirements.txt
bash application/image_classification/src/publisher/docker.sh prepare --wheelhouse /private/wheels --output /private/publisher-inputs
bash application/image_classification/src/subscriber/docker.sh prepare --wheelhouse /private/wheels --output /private/subscriber-inputs
bash application/image_classification/src/combined/docker.sh prepare --wheelhouse /private/wheels --output /private/combined-inputs
python3 application/image_classification/src/build_image.py function prepare --wheelhouse /private/wheels --output /private/function-inputs
python3 application/image_classification/src/build_image.py http_publisher prepare --wheelhouse /private/wheels --output /private/http-publisher-inputs
```

Retain each printed `expected.json` hash independently. Verify the allowlisted private context, fixed file modes, source-commit timestamps, complete file hashes, producer revision and full and relevant Git state. This guide participates in producer provenance. Record the later consumer revision separately. Every role includes the input manifest. The helper packages the [Continuum license](../../LICENSE) separately at `src/notices/Continuum-MIT.txt`. HTTP roles include the shared protocol and their component. The helper verifies the six separate model and label notices before acquisition. Combined includes both asset families and checks that overlapping inputs agree. Earlier private MQTT and combined contexts omitted the project license. Preparing them again changes their input hashes. Retain the original receipts with the results they identify.

### Asset cache

The helper reuses verified `application/image_classification/src/.asset-cache/<archive-sha256>.tgz` entries. Preseed only canonical owner-private mode-0600 files with one link inside the 0700 directory. Preserve mismatches and partial `acquire-*` diagnostics. Never overwrite an existing entry. Verify the winner of any concurrent download. On a miss use only the recipe’s fixed HTTPS sources with certificate checks, no ambient proxy, redirects or retries. The supervised child allows 600 seconds per archive, ten-second connect/read windows clipped to remaining time and 1,800 seconds aggregate.

Stream regular files and directories without extracting paths. Reject links, sparse entries, extended metadata, duplicate or escaping names and malformed headers. Check exact compressed sizes and hashes. Bound compressed and decoded sizes through gzip EOF including skipped data, headers, padding and trailers. Caps are 256 MiB for flowers, 128 MiB for model and 32 MiB for labels. Limit each archive to 8,192 members, each member to 128 MiB, each selected JPEG to 1 MiB and the flower license to 2 MiB.

## Build and verify

Use a separately qualified running rootless BuildKit instance, private quiescent storage, pinned `buildctl` and independent admission hash. The [shared admission code](../../infrastructure/oci_image_build.py) checks schema 1 `ContinuumQualifiedPrivateBuildkit` with integer `uid`, canonical `root`, nested `store` and `socket` paths and each path’s `_dev` and `_ino`, `listener_pid`, `listener_start_ticks`, `buildctl`, `buildctl_sha256`, `platform: linux/amd64` and `qualified_rootless_isolation: true`. Bind socket type, authenticated peer, process generation and a private copy of the exact client. The operator owns daemon lifecycle and storage. Keep isolation evidence separate from subsequent base resolution and actual sandbox execution.

```bash
bash application/image_classification/src/publisher/docker.sh build --prepared /private/publisher-inputs --expected-sha256 EXPECTED_SHA --builder-admission /private/builder.json --builder-admission-sha256 ADMISSION_SHA --output /private/publisher-build --timeout-seconds 1800
```

Use the matching wrapper or `python3 application/image_classification/src/build_image.py ROLE build` with the same arguments. Recheck the snapshot, one stage and literal pinned FROM on line one. Use `dockerfile.v0`, network-isolated RUN, offline hash-checked binary wheels and `pip check` where applicable. Retain gzip OCI, metadata and raw logs. [Timestamp rewriting](https://github.com/moby/buildkit/blob/v0.34.1/docs/build-repro.md#source_date_epoch) uses `SOURCE_DATE_EPOCH`. Verify platform, graph, blobs, leaf/config and ordered uncompressed layer DiffIDs. Retain attestations for separate verification.

Limits are 128 MiB per input, 32 wheels totaling 256 MiB, 512 MiB OCI, 1 GiB expanded layers, 4,096 archive members and 1–3,600 seconds. Support gzip and plain tar layers. At the monitored 16 MiB combined log limit the helper stops the exact client. Polling permits overshoot. Preserve `observed.json` with expected/admission hashes, command, artifacts and outcome. Keep primary errors and cancellation, secondary receipt and cleanup failures, partial outputs and uncertainty about builder effects. Inspect the retained attempt and builder before a fresh invocation.

### Selected cold two-store qualification ordering

The A3/B3 development comparison passed for MQTT only. Its execution and retry grants have expired. For exact historical limits see `git show 8373ad2:application/image_classification/README.md` and the [failure records](../development/rework_release_handoff.md#workload-and-serving-evidence). For a separately admitted comparison use this order.

1. Check guest, SSH, disks, boot, workspace ownership, tools, UID/GID and subordinate maps. Account for all storage including mapped ownership and open-unlinked bytes, network, logs, processes and reserved cleanup. A mapped-UID footprint gap can invalidate resource proof.
2. Use fresh unprimed stores A then B. Before each first build observe socket, authenticated peer PID/start/executable, namespaces, mappings, slirp loopback isolation and the OCI/native/Linux-AMD64 sandbox worker policy. Record the observed daemon PID namespace. Never prewarm with separate pulls, FROM-only solves or cache imports.
3. Build publisher A, subscriber A, publisher B, subscriber B. During each publisher build require authenticated pinned base leaf/config/content resolution, actual uncached RUN, executor identity, namespace and cgroup observations and successful offline install. Hold missing proof before the subscriber. Preserve both A exports with verified controller readback before authorized quiescence and owned store reclamation. Keep B independent.
4. Preserve all contexts, notices, receipts, metadata, logs and four exports. Require same-role runnable leaf, config, ordered layer and DiffID equality. Outer indexes and attestations can differ. Keep failed attempts separate. Verify Bookworm ISA/CPU, real broker and sixty-flower execution and exact cleanup independently. Obtain separate publication approval.
