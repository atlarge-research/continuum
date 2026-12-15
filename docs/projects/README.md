# Research and teaching projects

Each guide links the source directory for cases, analysis and build inputs. Run commands from the repository root unless indicated. The [manifest](../reproduction_inventory.md#br23-projects-and-case-manifest) defines the selected results. Check [progress](../rework_kickoff.md#research-projects) before interpreting a prototype. For certification status see [`docs/release_certification_matrix.md`](../release_certification_matrix.md).

## Papers

| Guide | Selected work |
| --- | --- |
| [Continuum: Automate Infrastructure Deployment and Benchmarking in the Compute Continuum](fastcontinuum-2023.md) · FastContinuum 2023 | R01 QEMU placement, scaling, latency and Knative comparison. Figure 4 excludes deferred cloud-provider runs. |
| [The SPEC-RG Reference Architecture for the Compute Continuum](ccgrid-2023.md) · CCGrid 2023 | R02 original QEMU deployment, scaling and offloading model, Figures 6–8. |
| [Columbo: A Reasoning Framework for Kubernetes' Configuration Space](columbo.md) · ICPE 2025 | R03 selects one instrumented `call_1` trace. |
| [Memory Efficient WebAssembly Containers](wasm-memory.md) · Intel4EC 2025 | R12 targets all nine runtime configurations and three densities for Figures 3–10. |

## Theses and adaptations

| Author and guide | Selected work |
| --- | --- |
| Antonios Sklavos (2023) · [Exploring the Performance of Kubernetes-Deployed Containers](kata-isolation.md) | R07 targets the full evaluation. R04 is a separate startup gate. |
| Daniel Berzak (2023) · [Embedded Domain Specific Language: A Streamlined Approach for Framework Abstraction](typed-dsl.md) | R05 emits and verifies one typed experiment. |
| Edgardo Reinoso Campos · [Serverless Computing at the Edge in Precise Agriculture](edgeless-signal.md) | R06 adapts Edgeless to public PlantSounds data and Knative. The original proprietary workload is unavailable. |
| Gleb Mishchenko (2025) · [Network Simulation for AI in the Digital Continuum](cellular-network.md) | R14 compares the maintained translation workload on standard and Verizon LTE networks. |

## Teaching

[Prepare the classroom seed](../qemu_cache_contract.md#prepared-classroom-seed), then use the [MPI classroom lesson](mpi-classroom.md) to compare four-rank array addition on one VM, across VMs and with added delay. See [other projects and provenance](../reproduction_inventory.md#deferred-and-historical-dispositions) for work outside the selected scope.

## Citation

When using Continuum for research, cite the FastContinuum paper. The second entry covers the reference architecture.

```bibtex
@inproceedings{2023-jansen-continuum,
    author    = {Matthijs Jansen and
                 Linus Wagner and
                 Animesh Trivedi and
                 Alexandru Iosup},
    title     = {Continuum: Automate Infrastructure Deployment and Benchmarking in the Compute Continuum},
    booktitle = {Proceedings of the First FastContinuum Workshop, in conjunction with ICPE, Coimbra, Portugal, April, 2023},
    year      = {2023},
    url       = {https://atlarge-research.com/pdfs/2023-fastcontinuum-continuum.pdf},
}

@inproceedings{2023-jansen-refarch,
    author    = {Matthijs Jansen and
                 Auday Al-Duilamy and
                 Allesandro Vittorio Papadopoulos and
                 Animesh Trivedi and
                 Alexandru Iosup},
    title     = {The {SPEC-RG} Reference Architecture for the Compute Continuum},
    booktitle = {The 23rd IEEE/ACM International Symposium on Cluster, Cloud and Internet Computing, CCGRID 2023, Bangalore, India, May 1-4, 2023},
    year      = {2023},
    url       = {https://atlarge-research.com/pdfs/2023-ccgrid-refarch.pdf},
}
```

[FastContinuum slides](https://atlarge-research.com/talks/2023-continuum-framework-fastcontinuum.html) · [Reference architecture presentation](https://atlarge-research.com/talks/pres-2022-compsys-mjansen.html) · [Poster](https://atlarge-research.com/talks/poster-2022-ictopen-mjansen.html)

The IEEE Open Research Objects and Reusable/Research Objects Reviewed badges belong to the [CCGrid 2023 artifact](https://github.com/atlarge-research/continuum/tree/269e64834c93883127afc071a21220066ed4c445). Its reduced GCP experiments differ from the selected QEMU reproduction. [Artifact track](https://ccgrid2023.iisc.ac.in/call-for-artifacts/) · [Open Research badge](../images/Open_Research.png) · [Research Objects badge](../images/Research_Objects.png)
