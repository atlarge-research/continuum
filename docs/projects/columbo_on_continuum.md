# Instrumented Kubernetes on Continuum

[Columbo trace procedure](columbo.md) · [Kata and metrics](kube_kata_on_continuum.md) · [Development evidence](../development/rework_release_handoff.md#columbo-and-kata)

## BR23 instrumented Kubernetes

Keep stock Kubernetes inputs separate. [KubeControl](../../modules/software/kubecontrol/descriptor.py) consumes the R03 derivative for Columbo. [Kube Kata](../../modules/software/kube_kata/descriptor.py) shares the archive and image contracts with additional selections for R04. Check which source a case requires. Use generic planning, artifact staging and results. Keep instrumentation, native observations and paper-specific analysis in their owning modules and projects.

The old [override](../../roles/resource_manager/k8s_binary_override/defaults/main.yml) used `/mnt/sdb/matthijs/kubernetes-node-linux-amd64-v1270.tar.gz` (SHA-256 `bbae85b5c1c7a5bc288adcc0289d13b2a8923b000031dfac0e0e65e5b487786d`) with nested source `8d2d2d4c5c8cd57a2ad5c4b47714abd5c1127d4c7543a092e4344eb9a0cd5a38`. Recovered node and `archive-kube-compiled/v1270-optimized/` component identities matched the `a1e5db2` pilot. That comparison leaves the original source-to-build link unproved. The legacy role now requires an explicit archive. Use the verified node packages below for R03 and R04.

### Explicit software inputs

- Supply `node_artifact` with exactly `archive`, `sha256`, `manifest` and `manifest_sha256`. Use canonical absolute operator-owned paths and raw lowercase SHA-256. The [verifier](../../modules/software/kubecontrol/node_artifact.py) checks the schema-1 `ColumboPortableArtifactInputs` manifest, Linux/AMD64 platform, source and epoch, nine native requirement entries and the complete archive including six mode-0755 binaries. Limits are 16 MiB for the manifest and 640 MiB for the node archive.
- Under `image_pins` bind `kube-apiserver`, `kube-controller-manager`, `kube-scheduler` and `kube-proxy` to `source_ref: oci-archive:/absolute/archive@sha256:<leaf>` and `config_digest: sha256:<config>` from the matching verified exports. Use stock `registry.k8s.io` repositories with immutable pins for `etcd`, `coredns` and `pause`. Retain the [fixed Flannel manifest and two images](../../modules/software/kubernetes/runtime_assets.py).
- Verify the complete archive before preparing or reusing a base. After installation read the pinned manifest for the expected version and executable hashes. Compare them against the guests as required by the selected procedure. The [base recipe](../../modules/software/kubecontrol/runtime.py) includes the archive, manifest, source and member identities, native requirements and expected version. Check staged hashes and native closure before stopping kubelet. Install only the six admitted binaries. Recheck installed hashes and versions on each guest. Kubelet uses CGO and needs the actual Linux loader, libresolv, libpthread and libc. Verify immediate relocations in a clean environment. Check the target kernel, ISA and execution of the other eight CGO-disabled outputs too.
- Require Ready nodes and observed running images, container IDs, attempts and process identities. A static Pod’s mirror API UID differs from its file-defined UID. Verify owning Node and mirror annotations before comparing the native CRI UID. Use the API UID directly for kube-proxy. Permit instrumented kubectl stderr only on reviewed commands with matching records. Preserve unknown warnings as failures.

### Provenance and retrieval

Request one matching set of prepared files from an authorized operator. Start with the [R03](../../configs/profiles/software/kubecontrol.yaml) or [R04](../../configs/profiles/software/kube-kata.yaml) software template. Replace `/INPUT` with a canonical directory on the host running `continuum.py`. Copy `node.tar.gz`, its `expected.json` and the four `<component>/image.oci.tar` files there. Use regular files owned by your account. Give the input directory and each component directory mode `0700`. The [OCI loader](../../infrastructure/local_oci_source.py) checks the immediate parent of every image. R04 also needs the pinned Kata 3.1.3 archive.

Keep the template pins. The node and manifest hashes identify files. The image pins identify the runnable manifest and image configuration inside each export. R03 and R04 have different pins for all four components. See [artifact preparation](columbo.md#portable-artifact-preparation) for producing a new set.

The private development packages under [SCOPE](../development/rework_release_handoff.md) have these file hashes.

| Derivative | Node archive SHA-256 | Manifest SHA-256 |
| --- | --- | --- |
| R03 | `f243cb4940e2d8c967099280bb15884e0c19abf0dcfe5dacb0b4a12339a864d6` | `6ae44bed6eff011129a13222b82913975762e978499bd234aeac18061ff08f4d` |
| R04 successor | `1a93540528d0b68c41294f997d09c75ad682d383693d0470254571de7781b2b7` | `3ced1e3c3b523bf227cff953c1ba58dd65b25755057c554e16c7c23bcdc618d3` |

- R03 uses `colart-r03-node-archive-71080bd7c2b6d355/`, `colart-r03-component-contexts-20261116/` and `colart-r03-component-images-20261116/`. Source audit and receipts are in the [`8373ad2` archive](../development/rework_release_handoff.md) at lines 1198–1230, 1444 and 1464.
- R04 uses `kata-3.1.3-jaeger1.47-inputs-20261117/` with `r04-private-build-v1-20261124/`, `r04-node-archive-v1-20261125/` and `r04-component-images-v1-20261125/`. See lines 990–1008.

The files can move between disks. Access to an authorized source remains a prerequisite. At release verify clean acquisition without a personal mount, refusal of missing or changed inputs, actual use of the images and capability, and the empty-cache case. Existing receipts grant no publication authority.

## Current R03 verification

For the [current R03 requirement](../development/reproduction_inventory.md#br23-projects-and-case-manifest) use the [call_1 input](../../configs/experiments/parity/qemu_kubecontrol_empty/01_kubecontrol_empty_call.yaml) with the ordinary CLI, all three phases ending in `benchmark`, six finite current-Pod timings and bounds, machine-readable trace and CSV, and independent cleanup review.
