import { readFileSync } from "node:fs";
import { parseArgs } from "node:util";
import { stringify } from "yaml";

interface ImagePin {
  source_ref: string;
  config_digest: string;
}

interface ImagePins {
  publisher: ImagePin;
  subscriber: ImagePin;
}

interface RuntimeInputs {
  environment: string;
  software: string;
  image_pins: ImagePins;
}

export interface Workload {
  frequency: number;
  duration: number;
  applications_per_worker: number;
  application_worker_cpu: number;
  application_worker_memory: number;
  application_endpoint_cpu: number;
  application_endpoint_memory: number;
  image_pins?: ImagePins;
}

function object(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function keys(value: Record<string, unknown>, expected: string[]): boolean {
  return Object.keys(value).sort().join(",") === expected.sort().join(",");
}

function text(value: unknown): value is string {
  return typeof value === "string" && value.trim().length > 0;
}

function runtimeInputs(value: unknown): value is RuntimeInputs {
  if (!object(value) || !keys(value, ["environment", "software", "image_pins"]) ||
      !text(value.environment) || !text(value.software)) return false;
  const pins = value.image_pins;
  return object(pins) && keys(pins, ["publisher", "subscriber"]) &&
    ["publisher", "subscriber"].every((role) => {
      const pin = pins[role];
      return object(pin) && keys(pin, ["source_ref", "config_digest"]) &&
        text(pin.source_ref) && text(pin.config_digest);
    });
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

const { values } = parseArgs({
  options: { "runtime-inputs": { type: "string" } },
  strict: true,
  allowPositionals: false,
});
let emitted: Experiment = experiment;
if (values["runtime-inputs"] !== undefined) {
  const inputs: unknown = JSON.parse(readFileSync(values["runtime-inputs"], "utf8"));
  if (!runtimeInputs(inputs)) {
    throw new Error("Runtime inputs require exactly environment, software and publisher/subscriber image pins");
  }
  emitted = {
    ...experiment,
    use: { environment: inputs.environment, software: inputs.software },
    benchmark: {
      ...experiment.benchmark,
      config: { ...experiment.benchmark.config, image_pins: inputs.image_pins },
    },
  };
}
process.stdout.write(stringify(emitted));
