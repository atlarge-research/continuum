# Typed authoring example

[Source directory](../../projects/typed-dsl) · [Documentation index](../README.md)

This project ports Daniel Berzak's worked QEMU/Kubernetes image-classification example to canonical Continuum YAML. TypeScript checks the authoring structure. Continuum resolves profiles, validates numeric values and selectors, and creates the execution plan.

The source reference is Continuum commit `6879a42630a9f1d4ea6904c3236d93b5febb3e9f`. The original TypeScript entry point emitted JSON. This project emits one canonical experiment with a singular benchmark mapping. [Historical example](https://github.com/atlarge-research/continuum/blob/6879a42630a9f1d4ea6904c3236d93b5febb3e9f/legacy/input/dsl/src/bench_cloud.ts) · [Historical configuration builder](https://github.com/atlarge-research/continuum/blob/6879a42630a9f1d4ea6904c3236d93b5febb3e9f/legacy/input/dsl/src/configuration.ts)

| Input | Selected value |
| --- | --- |
| Cloud VMs | Two, each with 4 cores, 4 GiB and CPU quota 1.0 |
| Endpoint VMs | One, with 1 core, 1 GiB and CPU quota 0.5 |
| Network | Emulation enabled and the `4g` preset |
| Benchmark | Image classification at 5 Hz for 300 seconds |
| Worker application | CPU 3.5, memory 3.5 and one application per worker |
| Endpoint application | CPU 1 and memory 1 |

The VM shapes, quotas, preset and frequency come from the historical example. Worker and endpoint application values come from its TypeScript constructor defaults. The 300-second duration comes from the historical image-classification application default. The current `4g` preset specifies a 45 ms cloud/endpoint latency, 5 ms variability and 7.21 Mbit/s throughput. The experiment selects the cloud worker with both cluster and role, and endpoint participation comes from the endpoint runtime capability.

## Local toolchain

Use the repository's Python environment with PyYAML and Python 3.10 or later. Python 3.12 is used for this project's offline verification. Install the authoring tools only inside this project. The exact versions are Node 24.22.2, its bundled npm 11.19.1, TypeScript 5.9.3, Node types 24.10.1 and YAML 2.9.1. The dependency lock records package integrity values, including the Node types dependency.

From `projects/typed-dsl/`, acquire the Linux/x64 Node archive and verify its SHA-256 before extraction.

```sh
set -eu
mkdir -p .toolchain/node
curl --fail --location --output .toolchain/node-v24.22.2-linux-x64.tar.xz \
  https://nodejs.org/dist/v24.22.2/node-v24.22.2-linux-x64.tar.xz
printf '%s  %s\n' \
  48cc0e21e048790e54c0cf5749c2725005313d652651c40b7a21feb9697aaf75 \
  .toolchain/node-v24.22.2-linux-x64.tar.xz | sha256sum --check
tar -xJf .toolchain/node-v24.22.2-linux-x64.tar.xz \
  -C .toolchain/node --strip-components=1
export PATH="$PWD/.toolchain/node/bin:$PATH"
node .toolchain/node/lib/node_modules/npm/bin/npm-cli.js \
  ci --ignore-scripts --engine-strict --cache .toolchain/npm-cache
```

Keep the Python environment on `PATH` when running the checks below. The Node distribution and dependency metadata are public acquisition inputs. [Node checksums](https://nodejs.org/dist/v24.22.2/SHASUMS256.txt) · [TypeScript package](https://registry.npmjs.org/typescript/5.9.3) · [YAML package](https://registry.npmjs.org/yaml/2.9.1)

## Generate and verify

`src/author.ts` contains the typed example. `reference.yaml` independently declares the expected experiment. Both use the repository's `local-qemu` environment and `k8s-endpoint-runtime` software profiles.

```sh
set -eu
node .toolchain/node/lib/node_modules/npm/bin/npm-cli.js run build
node .generated/build/author.js > .generated/r05-dsl-k8s-image-4g.yaml
node .toolchain/node/lib/node_modules/npm/bin/npm-cli.js test
```

`verify.py` invokes the exact local Node executable, npm CLI and TypeScript compiler and checks their versions. A missing local tool fails with its required path. It compiles and emits a fresh case, compares complete resolved settings, plan and resume fingerprint with the reference, and checks the historical values and VM assignments explicitly. The experiment source paths and content hashes remain individually recorded.

The type-error fixture puts a string in `frequency`. Verification requires TS2322 on that field and an empty JavaScript output directory. The semantic check passes numeric zero through the normal YAML resolver and requires the frequency validation error. These checks create temporary files under ignored `.generated/` and invoke the ordinary offline resolver and planner.

## Runtime qualification

The default emission preserves the historical authoring example and its existing profile references. For a live run, supply `--runtime-inputs` with a private JSON file selecting the qualified environment, software and exact publisher/subscriber image identities. This changes those references only: VM specs, quotas, frequency, 300-second duration and application allocations remain the historical values above. The default software profile selects Kubernetes 1.27; the currently qualified modern workflow uses an explicit Kubernetes 1.35/Jammy software/environment profile. Record that stack change and the licensed flower inputs in the live evidence.

The JSON has exactly `environment`, `software` and `image_pins`; the pin family has exactly `publisher` and `subscriber`, each with nonempty `source_ref` and `config_digest` strings. Unknown arguments/fields and incomplete families fail before YAML emission. Continuum validates profile contents and image-reference/digest semantics. For example, replace the placeholders below with qualified identities and keep this file outside tracked source:

```json
{
  "environment": "./environment.yaml",
  "software": "./software.yaml",
  "image_pins": {
    "publisher": {
      "source_ref": "oci-archive:/absolute/private/publisher/image.oci.tar@sha256:<leaf>",
      "config_digest": "sha256:<config>"
    },
    "subscriber": {
      "source_ref": "oci-archive:/absolute/private/subscriber/image.oci.tar@sha256:<leaf>",
      "config_digest": "sha256:<config>"
    }
  }
}
```

Profile references retain normal Continuum resolution from the emitted YAML, including relative paths; they are not relative to the JSON file. Absolute private profile paths also work. For the relative example, place `environment.yaml` and `software.yaml` beside `r05-emitted.yaml`:

```sh
node .generated/build/author.js \
  --runtime-inputs /absolute/private/runtime-inputs.json \
  > /absolute/private/r05-emitted.yaml
```

The emitted YAML goes through the ordinary Continuum CLI, for example `python3 continuum.py /absolute/private/r05-emitted.yaml` from the repository root, under the normal physical-host admission workflow. The first slice and selected-field `4g` implementation now have development evidence. The [emitted three-VM development run](../rework_release_handoff.md#workload-and-serving-evidence) passed on `647c3f7`. For candidate qualification record emitted bytes, resolved profiles and pins, source revision, CLI/benchmark outcomes, resource/link evidence and owned teardown. This authoring handoff grants no publication or scientific/frozen-candidate acceptance. [Selected case contract](../reproduction_inventory.md#additional-nominated-workflows)
