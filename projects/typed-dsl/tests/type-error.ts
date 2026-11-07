import type { Workload } from "../src/author.js";

const invalid: Workload = {
  frequency: "five",
  duration: 300,
  applications_per_worker: 1,
  application_worker_cpu: 3.5,
  application_worker_memory: 3.5,
  application_endpoint_cpu: 1,
  application_endpoint_memory: 1,
};
void invalid;
