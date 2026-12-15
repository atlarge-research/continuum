# Maintained text translation

[Source directory](../../modules/benchmarks/text_translation) · [Documentation index](../README.md)

This procedure ports the published English-to-Dutch MQTT image pair through Continuum's existing single-worker lifecycle. Select `text_translation` with exactly one stock Kubernetes controller, one cloud worker and one endpoint, explicit matched image pins, one subscriber and a fresh QEMU deployment. The image references and configuration digests are in [fixture.py](../../modules/benchmarks/text_translation/fixture.py); their original release attribution and limits remain in the [workload provenance](translation-provenance.md).

The locked fixture contains all 53 stripped baked corpus lines and their ordered Dutch outputs from the packaged model. The published publisher computes `int((float(frequency) / 10) * duration)`; admission accepts only prefixes from one through 53 messages. Use `frequency: 1` and `duration: 530` for the complete corpus once at a configured nominal 0.1 Hz. This maintained baseline explicitly changes the duration; use identical inputs, model and resources for standard-network and Verizon cases. The independently reviewed first-line standard-network pilot remains valid with `frequency: 10` and `duration: 1`. Both [53-message development arms](../projects/cellular-network.md) passed. Frozen qualification remains open.

The subscriber uses one processing child to preserve the declared output order. CPU and memory allocations still follow the explicit current resource policy, with memory in GiB; the requested-resource receipt labels this maintained baseline. Configured frequency and effective nominal frequency are separate from achieved offer rate. Publisher replies retain the existing UTF-8 output followed by twenty timestamp bytes; this port adds no request protocol or unique-message claim.

Portable artifacts include the predeclared corpus/model expectation, actual Dutch inputs/outputs/replies, native CRI/Docker logs, marginal timing CSV and procedure-specific metadata. One-message metrics are explicitly raw finite points. Historical trimmed statistics may be unavailable, queue timing is unobserved in the published image, and cross-host wall-clock synchronization and model accuracy are not established. `runtime.reextract_result(directory)` verifies a moved result's hashes and reproduces its counts, output agreement and timing artifacts without running containers or loading a model. Re-extraction requires the recorded source and fixture revision; use the earlier recorded revision for historical one-line bundles.

The full fixture establishes offline locked-model output consistency only. Its first output agrees with the already-qualified native first-line pilot. Native agreement on the maintained fixture cannot establish translation accuracy. The fixture records the source reference JSON hash, recipe hashes, packaged runtime hash, model-file hashes and observed package/thread settings. Those settings describe the reference observation and impose no new runtime thread policy. Reference elapsed times are excluded from the fixture and supply no benchmark timing evidence.

[reference.py](../../modules/benchmarks/text_translation/reference.py) and [reference.Dockerfile](../../modules/benchmarks/text_translation/reference.Dockerfile) preserve the executed recipe: copy the baked corpus from the published publisher platform leaf into the published subscriber platform leaf, load its offline model, generate and decode sequentially with the unchanged operation, and export only JSON. The published source index pins in `PINS` remain unchanged; the recipe uses their known runnable platform leaves. With an existing qualified rootless BuildKit builder, run from the repository root:

```bash
buildctl --addr "$BUILDKIT_HOST" build \
  --frontend dockerfile.v0 \
  --local context=modules/benchmarks/text_translation \
  --local dockerfile=modules/benchmarks/text_translation \
  --opt filename=reference.Dockerfile \
  --output type=local,dest=.tmp/text-translation-reference
```

The generation step uses `RUN --network=none`; acquiring the pinned images may require network access. The ignored cache receives `reference.json`; model assets remain in acquired containers and outside tracked source. Compare ordered text and identities when checking another reference; elapsed times need not reproduce the recorded source JSON hash. The corpus import's exact provenance/license remains unresolved as documented in the workload provenance; this port grants no publication authority, historical thesis reproduction, historical-equivalence, frozen-candidate or scientific acceptance.
