# Empty workload with Kata

[Benchmark inputs](../../modules/benchmarks/empty_kata/descriptor.py) · [Kata procedure](../projects/kube_kata_on_continuum.md#r04-startup-procedure) · [Legacy source](../../application/empty_kata)

Use the pinned `ansk/empty` worker in the [R04 case](../../configs/experiments/parity/qemu_kube_kata_empty_startup/01_kube_kata_empty_pod.yaml). Preserve native Start and End lines, runtime identity and trace bindings. The shell can print End even if sleep fails. [Columbo](empty.md) uses another pin.

The [Alpine recipe](../../application/empty_kata/empty_alpine_src/Dockerfile) matches the image command. The worker’s only layer matches Alpine 3.18.4 for Linux/amd64 at `docker.io/library/alpine@sha256:48d9183eb12a05c99bcc0bf44a003607b8e941e1d4f41f9ad12bdcc4b5672f86`. The build revision remains unknown. The [Python recipe](../../application/empty_kata/src/Dockerfile) uses a different workload. The historical [build script](../../application/empty_kata/src/docker.sh) pushes public tags and requires explicit publication approval.
