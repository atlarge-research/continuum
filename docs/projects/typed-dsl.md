# R05 typed authoring example

[Source](../../projects/typed-dsl) · [Selected case](../development/reproduction_inventory.md#additional-nominated-workflows) · [CLI pilot](../development/rework_release_handoff.md#workload-and-serving-evidence)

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

Default output preserves the historical authoring inputs and uses the Kubernetes 1.27 profile. For the [development workflow](../applications/image_classification.md) use `--runtime-inputs` with a private JSON file. Select the Kubernetes 1.35/Jammy profiles and both image identities. Keep the listed VM specs, quotas, preset, demand and allocations fixed. Record the stack change and licensed flower inputs.

Supply exactly `environment`, `software` and `image_pins`. Each of `publisher` and `subscriber` requires nonempty `source_ref` and `config_digest` strings. Unknown arguments or fields and incomplete families fail before YAML emission. Continuum validates profile contents and image semantics. Replace the placeholders with verified identities.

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

Resolve relative profiles from the emitted YAML. For this example place both beside `r05-emitted.yaml`. Absolute private profile paths also work. Run the emitter from `projects/typed-dsl/`.

```sh
node .generated/build/author.js \
  --runtime-inputs /absolute/private/runtime-inputs.json \
  > /absolute/private/r05-emitted.yaml
```

After [physical-host admission](../guides/smoke_runner_isolation.md) use `python3 continuum.py /absolute/private/r05-emitted.yaml` from the repository root. The `647c3f7` pilot completed the three-VM case. Candidate evidence still requires emitted bytes, source revision, resolved profiles and pins, CLI and benchmark outcomes, effective resource and `4g` link checks and owned teardown.
