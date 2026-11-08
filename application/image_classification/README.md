# Image classification

The publisher sends the approved 60-image flower fixture over MQTT. The subscriber classifies the images with MobileNetV1 1.0/224 and returns the original timing payload. Publisher and subscriber have private candidate build recipes below. Qualification of the combined recipe remains open.

- **Image generator.** Emulates a security camera that generates a configured number of images per second. It runs on endpoints and can offload processing.
- **Image processor.** Classifies generated images on the assigned resources.

## Approved asset transition

BR23 uses the approved licensed 60-image flower subset, selected as twelve lexically first JPEGs per category from TensorFlow's five-category archive, SHA-256 `4c54ace7911aaffe13a365c34f650e71dd5bf1be0a58b464e5a7183e3e595d9c`. The publisher/subscriber preparation workflow acquires and verifies role-specific assets in the ignored `src/.asset-cache/` directory. Git retains the [source and selection manifest](src/assets/inputs.json), [flower notice](src/assets/flower60.NOTICE.txt) and acquisition recipe. The notice preserves the archive's CC-BY-2.0 declaration and all sixty per-image attribution lines. JPEGs and model weights enter verified private contexts and containers from the cache. Existing tracked ImageNet/model binaries await exact removal approval and serve as historical inputs. New image qualification remains open. Research results identify the changed input set and the Knative backend where used. [Image release contract](../../docs/runtime_execution_pipeline.md#br23-workload-image-release)

## Folders

- **Combined.** Docker source for local processing on endpoints, including generation and processing.
- **Images.** Historical tracked ImageNet inputs awaiting approved removal. The active BR23 fixture is the acquired licensed flower subset, cycled as more images are needed.
- **Model.** Historical tracked MobileNet files awaiting approved removal. Active preparation acquires the exact pinned TensorFlow MobileNetV1 1.0/224 model and labels into the ignored cache.
- **Publisher.** Image generator that publishes to the cloud or edge MQTT broker.
- **Subscriber.** Image processor subscribed to its local cloud or edge MQTT broker.

## How to use

The following mutable image tags are historical references. Current pilot execution uses independently verified immutable leaf/config pins.

- redplanet00/kubeedge-applications:image_classification_subscriber
- redplanet00/kubeedge-applications:image_classification_publisher
- redplanet00/kubeedge-applications:image_classification_combined

## Building and updating

Publisher and subscriber pin a CPython 3.12 Bookworm linux/amd64 leaf in their Dockerfiles. `requirements.in` records direct dependencies. `requirements.txt` records the complete wheel closure and SHA-256 hashes. Both select Paho MQTT 2.2.0 callback API v2 and MQTT v3.1.1, retaining numeric connection logs and the original topics, framing, QoS and print protocol. Subscriber uses LiteRT 2.3.0, NumPy 2.5.4 and Pillow 13.0.0. Historical pilot image identities retain their separate receipts.

Supply an acquired exact wheelhouse and fresh output paths beneath an existing canonical parent. Preparation creates an owner-private allowlisted context, normalizes file modes and timestamps to the source commit epoch, and records every input hash plus producer Git revision and full/relevant dirty status. `consumer_git` remains null until the later experiment consumer records its revision separately. Publisher selects the sixty flower members in the manifest and maps their unmodified bytes to `flower_<category>_<rank>.JPEG`. Subscriber selects the exact archived model and labels. Each context includes the source manifest, and the publisher context includes `flower60.NOTICE.txt`. Subscriber validates the six fixed version 1 model/label notice files against their manifest lengths and SHA-256 values before asset acquisition, then copies them beneath `src/notices/` and records their prepared identities. The bundle is limited to 64 KiB. Existing Dockerfile copies embed the notices beneath `/function/notices/`. The MQTT framing, message count and inference protocol retain their existing behavior. The build receipts identify the new input set and its manifest hash, while older prepared receipts retain a historical input label.

```bash
bash application/image_classification/src/publisher/docker.sh prepare --wheelhouse /private/wheels --output /private/publisher-inputs
bash application/image_classification/src/subscriber/docker.sh prepare --wheelhouse /private/wheels --output /private/subscriber-inputs
```

Retain the printed `expected.json` SHA independently. Preparation and the build's fresh context check require the fixed literal pinned FROM as the first line, exactly one stage, and the supported Dockerfile syntax. Offline pip installs use hashes and binary wheels, followed by `pip check`. RUN instructions use network isolation. Acquire the pinned FROM leaf into the private builder store as needed before building. Frontend base-resolution networking remains part of independent builder qualification.

Preparation reuses hash-verified cached archives without network access. A cache miss requests only the fixed role-specific HTTPS sources in the recipe, with normal certificate verification, no ambient proxy, no redirects and no retries. A supervised child enforces a 600-second archive deadline and 10-second connect/read windows clipped to the remaining deadline. The preparation call limits aggregate acquisition to 1800 seconds. Cache entries use their archive SHA-256 plus `.tgz` as the filename. Preseeded entries must be canonical owner-private regular files with mode `0600` and one link inside the `0700` cache directory. A mismatched entry fails and stays preserved. Acquisition attempts retain bounded diagnostics and partial downloads beneath their own `acquire-*` directory. Successful promotion never replaces an existing entry, and a concurrent winner must independently match the same pin.

Archive verification streams regular files and directories without extracting paths. It rejects links, sparse records, extended metadata, duplicate or escaping names and malformed headers. Compressed and full decoded caps are 256 MiB for flowers, 128 MiB for the model and 32 MiB for labels, with exact compressed size and SHA checks. Decoded accounting includes skipped payloads, headers, padding and trailing bytes through gzip EOF. Each archive allows at most 8192 members and 128 MiB per member. Selected photos are limited to 1 MiB each and the archived flower license to 2 MiB. Only the selected role inputs enter the context. Repository tests use small synthetic archives and fake transport sinks.

Building requires a previously independently qualified, running, owner-isolated rootless BuildKit instance and pinned `buildctl`. The caller qualifies rootless isolation and daemon/storage configuration. The helper binds canonical private roots, socket UID/type/inode, authenticated Unix peer PID/UID, live PID start ticks and pinned client bytes, then executes a private client copy. Builder lifecycle, configuration and storage management remain with the qualified operator.

The admission JSON has fixed fields. They include `kind` = `ContinuumQualifiedPrivateBuildkit`, `schema_version` = 1, integer `uid`, canonical absolute `root`, `root_dev`, `root_ino`, canonical `store` below root, `store_dev`, `store_ino`, canonical `socket` below root, `socket_dev`, `socket_ino`, `listener_pid`, `listener_start_ticks`, canonical `buildctl`, `buildctl_sha256`, `platform` = `linux/amd64`, and `qualified_rootless_isolation` = true. Independent builder qualification must supply the identity fields and admission SHA.

```bash
bash application/image_classification/src/publisher/docker.sh build --prepared /private/publisher-inputs --expected-sha256 EXPECTED_SHA --builder-admission /private/builder.json --builder-admission-sha256 ADMISSION_SHA --output /private/publisher-build --timeout-seconds 1800
```

Subscriber accepts the same arguments through its wrapper. The fixed frontend is `dockerfile.v0`, producing local gzip OCI, BuildKit metadata and raw stdout/stderr. The OCI exporter requests `rewrite-timestamp=true` with `SOURCE_DATE_EPOCH` to normalize filesystem timestamps, following [BuildKit’s reproducibility guidance](https://github.com/moby/buildkit/blob/v0.34.1/docs/build-repro.md#source_date_epoch). Matching runnable leaf/config digests and layer diff IDs across two fresh builder stores still requires native comparison. Verification covers raw blobs, leaf/config/platform and ordered streamed uncompressed layer diff IDs. Attestation manifests are retained as metadata, with provenance verification still open.

Limits are 128 MiB per input, 256 MiB total wheelhouse, 512 MiB OCI archive, 1 GiB total uncompressed layers, 4096 archive members and a 1–3600 second timeout. A monitored 16 MiB combined log budget terminates the exact client when exceeded. Output can overshoot between polls. Supported layer streams are gzip and plain tar.

`observed.json` records exact expected/admission hashes, command, artifacts and runnable leaf/config. Failure retains its primary error, raw logs and partial outputs, exits nonzero and prints the receipt path. KeyboardInterrupt/SystemExit attempt a failed receipt and rethrow the original cancellation with a receipt locator and builder-effect uncertainty note. Receipt-publication and exact-client cleanup errors stay secondary. Recovery requires inspection of the preserved attempt and the independently managed builder before a fresh invocation.

Keep allocations private and quiescent during invocation. The supported output is a local OCI archive. Publication requires separate explicit approval. Two clean builds, image-content review, Bookworm execution, real broker compatibility and distribution approval remain qualification gates.

## Exact model and internal fixture provenance

`model.tflite` SHA-256 is `a6e60eb9b50ca82aedbe12f1340b3bfbc57d1e771b71d2f98bfed3cd01e339f9`. It is member `./mobilenet_v1_1.0_224.tflite` of the February 2018 archive, SHA-256 `1ccb74dbd9c5f7aea879120614e91617db9534bdfaa53dfea54b7c14162e126b`. Acquire and verify both archive and member hashes before preparation. [TensorFlow model archive](https://storage.googleapis.com/download.tensorflow.org/models/mobilenet_v1_2018_02_22/mobilenet_v1_1.0_224.tgz)

`labels.txt` SHA-256 is `0b3bf061c4308369f2bba235681459528ea80dbb97c8abd697d2d1ff07dfbc98`. It is member `mobilenet_v1_1.0_224/labels.txt` of the frozen archive, SHA-256 `366a2d53008df0d2a82b375e2020bbc57e43bbe19971370e47b7f74ea0aaab91`. Verify both archive and member hashes. [TensorFlow label archive](https://storage.googleapis.com/download.tensorflow.org/models/mobilenet_v1_1.0_224_frozen.tgz)

The [model/label notice](src/assets/model-labels.NOTICE.txt) and versioned binding in [inputs.json](src/assets/inputs.json) package the complete recovered Google/AOSP Apache text and release statement, Arm MIT license and exact label sidecar, and Princeton WordNet 3.0 license. The Google/AOSP statement names the February 2018 archive and licenses its distinct converted asset. It corroborates release provenance without establishing byte equality or a blanket original-archive grant. The exact-byte Arm label attribution retains SPDX `LicenseConcluded: NOASSERTION`. All 1000 ordered noun expressions match WordNet 3.0 through the pinned ImageNet synset ordering, whose TensorFlow source provenance is recorded separately. Both original TensorFlow archives contain no LICENSE or NOTICE member. These source identities and recovered notices leave underlying training-data rights and complete downstream rights coverage separately reviewable. Publication and distribution require separate authorization.

The approved flower substitution requires its recorded attribution and new image/protocol qualification. Research results identify the changed 60-image benchmark fixture. Previous CPU candidate probes apply to their historical input bytes. Historical output equivalence and actual Bookworm/broker qualification remain open. Preserve failed fixture attempts separately from accepted evidence.

## Runtime behavior

The main process owns the MQTT client and queue. Paho's network loop uses a background thread to handle arrivals. A `multiprocessing.Pool` runs `CPU_THREADS` worker processes, each performing inference with LiteRT `num_threads=1`.

The framework sets the generation rate. The publisher uses time and sleep calls to pace its image sends.

## Staged Knative HTTP adapters

The selected serverless workflow uses Knative Serving and the approved flower fixture. The staged `knative_protocol.py`, `knative_function.py` and `knative_publisher.py` implement a separate HTTP protocol for later image and runtime integration. The MQTT workflow above retains its existing source and metrics. Historical OpenFaaS sources preserve their original backend and input attribution. These adapters provide offline behavior tests. Image construction, native model predictions, compatible Kubernetes 1.35, Serving and ingress versions, private registry access, route reachability, scaling and actual workflow qualification remain required integration gates. [Selected workflow requirements](../../docs/reproduction_inventory.md#knative-serverless-qualification-for-br23)

Each request binds a run, publisher, sequence, exact manifest sample, input set, manifest hash and JPEG hash. The function verifies the declared fixture, model and labels before serving. It loads one LiteRT interpreter per process, serializes inference and returns five indexed predictions with the exact request and model identities. The pinned label contract has 1,001 indexed rows, including background at index zero, and permits class indices zero through 1,000. Function startup checks this cardinality, and the publisher rejects predictions outside it before counting completion. The publisher accepts completion only after validating the full response. Strict JSON, base64, image dimensions and byte caps bound accepted payloads. The exact tracked manifest is the source authority. Updating it requires review of its adapter hash binding.

The publisher cycles the sixty manifest entries in their recorded order for an explicit request count. Each endpoint keeps one request in flight and opens a fresh HTTP connection per invocation. Frequency is the desired offered rate. Responses that outlast the desired interval reduce the achieved rate, and evidence records actual starts and schedule lag. Requests have five-second socket operation timeouts and a thirty-second absolute deadline owned by the dedicated Linux publisher main thread. The process requires exclusive SIGALRM timer ownership. The future runtime must supervise the complete process and retain stdout JSONL, stderr and its exit status. HTTP routes and an optional ingress Host header are explicit inputs. TLS transport requires a separately reviewed integration step.

Publisher round-trip intervals use its monotonic clock. Function service durations use the function process's monotonic clock from bounded request decoding through result construction. Socket wait and model startup precede the service interval. Persistent model loading changes the historical OpenFaaS lifecycle, which loaded the model per request. Results must name the Knative backend, flower input set, connection policy and these timing boundaries. Cross-host clocks provide attribution only. Historical one-way latency and scientific output equivalence require separate comparison.

The entrypoints below describe the staged interfaces for a future verified context containing the adapters, pinned dependencies and acquired assets. They are outside the supported experiment CLI until runtime integration is reviewed. `--images-root` names the prepared context root containing the manifest's `src/images/` paths. Acquisition and container build recipes remain with the existing image workflow.

```bash
PORT=8080 python3 -m application.image_classification.src.knative_function --model /private/function/model.tflite --labels /private/function/labels.txt --manifest /private/function/inputs.json --threads 1
python3 -m application.image_classification.src.knative_publisher --route http://admitted-ingress/classify --host-header admitted-service.example --run-id RUN_ID --publisher-id ENDPOINT_ID --manifest /private/publisher/inputs.json --images-root /private/publisher/context --count 150 --frequency-hz 5
```

Offline tests use synthetic JPEG bytes and stubbed inference dependencies. They check identity matching, preprocessing calls, persistent allocation, HTTP framing, pacing, failure evidence and actual loopback transport deadlines. Actual model correctness and licensed fixture predictions require qualified native execution. R06 tomato preprocessing, model, fixture and predictions remain separate work. Active OpenFaaS removal awaits the reviewed replacement gates.
