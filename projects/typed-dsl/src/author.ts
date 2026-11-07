import { stringify } from "yaml";

export interface Workload {
  frequency: number;
  duration: number;
  applications_per_worker: number;
  application_worker_cpu: number;
  application_worker_memory: number;
  application_endpoint_cpu: number;
  application_endpoint_memory: number;
}

interface Cluster {
  id: string;
  tier: "cloud" | "endpoint";
  resources: {
    vms: {
      count: number;
      spec: { cores: number; memory_gb: number; cpu_quota: number };
    };
  };
}

interface Experiment {
  schema_version: 1;
  kind: "ContinuumExperiment";
  use: { environment: string; software: string };
  run: {
    targets: ("infrastructure" | "software" | "benchmark")[];
    registry_refresh: "missing" | "all";
  };
  infrastructure: {
    clusters: Cluster[];
    network: {
      emulation: boolean;
      wireless_preset: "4g";
      overrides: Record<string, number | string>;
    };
  };
  benchmark: {
    id: string;
    type: "image_classification";
    assign_to: { match: { cluster: string; role: "worker" } };
    config: Workload;
  };
}

// The Python resolver applies profile defaults and checks numeric constraints.
const experiment = {
  schema_version: 1,
  kind: "ContinuumExperiment",
  use: { environment: "local-qemu", software: "k8s-endpoint-runtime" },
  run: {
    targets: ["infrastructure", "software", "benchmark"],
    registry_refresh: "missing",
  },
  infrastructure: {
    clusters: [
      {
        id: "cloud-1",
        tier: "cloud",
        resources: {
          vms: { count: 2, spec: { cores: 4, memory_gb: 4, cpu_quota: 1 } },
        },
      },
      {
        id: "endpoint-1",
        tier: "endpoint",
        resources: {
          vms: { count: 1, spec: { cores: 1, memory_gb: 1, cpu_quota: 0.5 } },
        },
      },
    ],
    network: { emulation: true, wireless_preset: "4g", overrides: {} },
  },
  benchmark: {
    id: "r05-dsl-k8s-image-4g",
    type: "image_classification",
    assign_to: { match: { cluster: "cloud-1", role: "worker" } },
    config: {
      frequency: 5,
      duration: 300,
      applications_per_worker: 1,
      application_worker_cpu: 3.5,
      application_worker_memory: 3.5,
      application_endpoint_cpu: 1,
      application_endpoint_memory: 1,
    },
  },
} satisfies Experiment;

process.stdout.write(stringify(experiment));
