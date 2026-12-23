# Maintained text translation

[Procedure](../../modules/benchmarks/text_translation) · [R14 cases and comparison](../projects/cellular-network.md) · [Image release and attribution](translation-provenance.md)

Use `text_translation` on fresh QEMU with exactly one stock Kubernetes controller, one cloud worker and one endpoint. Set `applications_per_worker: 1` and supply the matched CPU/amd64 publisher and subscriber [index and config digests](../../modules/benchmarks/text_translation/fixture.py). Verify the trusted platform leaves separately during staging. The model is `Helsinki-NLP/opus-mt-en-nl` revision `8aad73b34ff36c090e7fc8a2eb7e2e7cca235d31`.

The publisher sends `int((float(frequency) / 10) * duration)` messages. Use a prefix of one to 53 stripped corpus lines. The first-line pilot used `frequency: 10` and `duration: 1`. R14 uses a longer duration for one full pass per network. Record the configured value, nominal frequency and achieved rate separately. The subscriber uses one processing child to preserve order. Record CPU and GiB allocations. Replies contain UTF-8 output followed by twenty timestamp bytes.

## Verify the result offline

Pass the moved directory containing `result.json` to [`runtime.reextract_result(directory)`](../../modules/benchmarks/text_translation/runtime.py). Use the recorded source and fixture revision for historical one-line bundles. Recheck hashes, native CRI/Docker logs, matched images, expected English inputs and Dutch outputs, ordered processing and replies, counts and marginal timing CSV. Single-message points are raw. Trimmed statistics can be unavailable. Keep missing queues, clock uncertainty, possible duplicate delivery and translation accuracy outside the output-agreement claim.

## Rebuild the reference

The [recipe](../../modules/benchmarks/text_translation/reference.Dockerfile) copies the published corpus into the subscriber image. [Generation](../../modules/benchmarks/text_translation/reference.py) loads the packaged model offline and decodes each line sequentially. The fixture records source JSON, recipe, runtime and model hashes plus observed package and thread settings. Those settings describe the reference only. Use an admitted rootless BuildKit builder from the repository root. Acquisition may need network access.

```bash
buildctl --addr "$BUILDKIT_HOST" build \
  --frontend dockerfile.v0 \
  --local context=modules/benchmarks/text_translation \
  --local dockerfile=modules/benchmarks/text_translation \
  --opt filename=reference.Dockerfile \
  --output type=local,dest=.tmp/text-translation-reference
```

Generation uses `RUN --network=none`. Check ordered text and identities in the ignored `reference.json` output. Elapsed times can change the file hash and supply no workload timing evidence. Keep model assets outside tracked source. See the [corpus attribution and limits](translation-provenance.md#licensing-and-remaining-provenance-limits). The thesis model remains unverified. Obtain separate review and approval before any publication.
