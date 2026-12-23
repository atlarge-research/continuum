# Empty control-plane workload

[Benchmark inputs](../../modules/benchmarks/empty/descriptor.py) · [Columbo procedure](../projects/columbo.md) · [Legacy source](../../application/empty)

The [R03 case](../../configs/experiments/parity/qemu_kubecontrol_empty/01_kubecontrol_empty_call.yaml) pins a recovered Alpine shell image. Verify `Start the application` and `End the application` around the sleep against the current Pod and container. A printed marker alone cannot establish successful completion.

The [historical Alpine recipe](https://github.com/atlarge-research/continuum/blob/b2aeeec9fba155cde7330f7cf0c679aaa580ee52/application/empty/src/Dockerfile) matches the image command. It used `alpine:latest`. The index recorded by BuildKit matches Alpine 3.20.0. Its Linux/amd64 manifest `docker.io/library/alpine@sha256:216266c86fc4dcef5619930bd394245824c2af52fd21ba7c6fa0e618657d4c3b` has the same single layer as the worker. These matches identify inputs without proving the original source revision.

The [Python recipe](../../application/empty/src/Dockerfile) uses different bytes. The historical [build script](../../application/empty/src/docker.sh) pushes public tags and requires explicit publication approval.
