# Empty control-plane workload

[Benchmark inputs](../../modules/benchmarks/empty/descriptor.py) · [Columbo procedure](../projects/columbo.md) · [Legacy source](../../application/empty)

The [R03 case](../../configs/experiments/parity/qemu_kubecontrol_empty/01_kubecontrol_empty_call.yaml) pins a recovered Alpine shell image. Verify `Start the application` and `End the application` around the sleep against the current Pod and container. A printed marker alone cannot establish successful completion.

The [Python recipe](../../application/empty/src/Dockerfile) uses different bytes. The historical [build script](../../application/empty/src/docker.sh) pushes public tags and requires explicit publication approval.
