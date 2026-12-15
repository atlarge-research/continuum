# Empty workload with Kata

[Benchmark inputs](../../modules/benchmarks/empty_kata/descriptor.py) · [Kata procedure](../projects/kube_kata_on_continuum.md#r04-startup-procedure) · [Legacy source](../../application/empty_kata)

Check the pinned `ansk/empty` worker image in the [R04 case](../../configs/experiments/parity/qemu_kube_kata_empty_startup/01_kube_kata_empty_pod.yaml). Preserve native Start and End lines, runtime identity and trace bindings. [Columbo](empty.md) uses another pin. Neither the [Alpine example](../../application/empty_kata/empty_alpine_src/Dockerfile) nor the [Python recipe](../../application/empty_kata/src/Dockerfile) establishes identity with the R04 image. The historical [build script](../../application/empty_kata/src/docker.sh) pushes public tags and requires explicit publication approval.
