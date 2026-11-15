"""One endpoint's finite publisher, evidence and independent cleanup authority."""

from dataclasses import dataclass, field
import json
import re
from typing import TYPE_CHECKING

from modules.benchmarks.kernel_resources import ProcessDisappeared
from modules.benchmarks.execution import docker_image_matches, owned_docker_container_matches
from modules.benchmarks.image_classification import resources
from modules.benchmarks.knative_image_classification import contract
from modules.infrastructure.qemu.deployment_state import GuestBinding

if TYPE_CHECKING:
    from modules.benchmarks.knative_image_classification.runtime import _Run


@dataclass
class Publisher:
    """Keep each endpoint's observed container identity separate from its peers."""

    run: "_Run"
    guest: GuestBinding
    container_id: str | None = None
    image_id: str | None = None
    create_attempted: bool = False
    directory_created: bool = False
    kernel_samples: list = field(default_factory=list)

    def artifact(self, suffix):
        """Name raw evidence by the exact planned endpoint VM ID."""
        return f"publisher-{self.guest.vm_id}.{suffix}"

    @property
    def required_artifacts(self):
        """Require every planned participant, even if its execution fails early."""
        return tuple(self.artifact(suffix) for suffix in
                     ("route.http", "created.json", "final.json", "stdout", "stderr"))

    @property
    def docker_directory(self):
        """Use an exclusively created private client directory in this endpoint."""
        return f"/tmp/continuum-knative-docker-{self.run.token}-{self.guest.vm_id}"

    @property
    def name(self):
        """Bind container names to the invocation and exact endpoint."""
        return f"knative-publisher-{self.run.token}-{self.guest.vm_id}"

    def docker(self, *arguments, timeout=30):
        """Use only the admitted endpoint's local Docker daemon."""
        return self.run.command(self.guest,
            ("/usr/bin/docker", "--host=unix:///var/run/docker.sock", "--config",
             self.docker_directory, *arguments), timeout=timeout)

    def probe_route(self):
        """Retain this endpoint's actual route response before measured requests."""
        raw = self.run.command(self.guest,
            ("/usr/bin/curl", "--disable", "--noproxy", "*", "--proto", "=http", "--http1.1",
             "--silent", "--show-error", "--max-time", "10", "--max-filesize", "65536",
             "--include", "--header", "Host: " + self.run.host,
             self.run.route.removesuffix("/classify") + "/healthz"), timeout=15)
        self.run.save(self.artifact("route.http"), raw)
        headers, separator, body = raw.partition(b"\r\n\r\n")
        status = headers.split(b"\r\n", 1)[0].split()
        if (not separator or len(status) < 2 or status[1] != b"200"
            or not status[0].startswith(b"HTTP/")):
            response = headers.split(b"\r\n", 1)[0][:200].decode("ascii", "replace")
            raise ValueError("Endpoint Knative health route did not return HTTP 200: " + response)
        health = json.loads(body)
        if (not isinstance(health, dict) or set(health) != {"ready"}
            or health["ready"] is not True):
            raise ValueError("Unexpected function health response through Knative ingress")

    def prepare(self):
        """Pull and create without starting, so every peer can be prepared first."""
        self.run.forwards.assert_live()
        self.run.command(self.guest, ("mkdir", "-m", "700", "--", self.docker_directory))
        self.directory_created = True
        image = self.run.images["publisher"][1]
        self.docker("pull", image.immutable_ref, timeout=120)
        inspected, = json.loads(self.docker("image", "inspect", image.immutable_ref))
        if not docker_image_matches(inspected, image.immutable_ref,
                                    image.identity.manifest_digest, image.identity.config_digest):
            raise ValueError("Publisher Docker image differs from its verified input")
        self.image_id = inspected["Id"]
        allocation = resources.allocations(self.run.options)["publisher"]
        arguments = ["create", "--name", self.name, "--network", "host",
                     "--cpus", str(allocation["cpu_millicores"] / 1000),
                     "--memory", str(allocation["memory_bytes"]), "--read-only",
                     "--tmpfs", "/tmp:rw,nosuid,nodev,size=16m"]
        for key, value in contract.labels(self.run.token, self.run.procedure).items():
            arguments.extend(("--label", key + "=" + value))
        arguments.extend((image.immutable_ref, "--route", self.run.route,
            "--host-header", self.run.host, "--run-id", self.run.token,
            "--publisher-id", self.guest.name, "--count", str(self.run.options["count"]),
            "--frequency-hz", str(self.run.options["frequency_hz"])))
        self.create_attempted = True
        cid = self.docker(*arguments).decode().strip()
        if re.fullmatch(r"[0-9a-f]{64}", cid) is None:
            raise ValueError("Missing newly created publisher container identity")
        self.container_id = cid
        inspected = self.inspect()
        self.run.save(self.artifact("created.json"), inspected)
        self.run.observe("publisher", self.guest, inspected["Image"])

    def start(self):
        """Start only the exact newly created container, under the group's deadline."""
        self.inspect()
        self.docker("start", self.container_id)
        self.sample_kernel()

    def sample_kernel(self):
        """Observe a running finite publisher or retain an explicit unobserved terminal window."""
        state = self.inspect()["State"]
        if not state["Running"]:
            self.kernel_samples.append({"status": "unobserved", "state": state,
                "reason": "publisher was no longer running at the first kernel observation"})
            return
        request = {"pid": state["Pid"], "container_id": self.container_id,
                   "runtime": "docker", "pod_uid": None}
        try:
            sample = self.run.sample_kernel(self.guest, request,
                resources.allocations(self.run.options)["publisher"])
        except ProcessDisappeared as error:
            after = self.inspect()["State"]
            if (after["Running"] or after["Status"] != "exited"
                or after["ExitCode"] != 0 or after["OOMKilled"]):
                raise
            self.kernel_samples.append({"status": "unobserved", "request": request,
                "state": after, "reason": "kernel read failed and publisher is now exited",
                "error": str(error)})
            return
        after = self.inspect()["State"]
        if after["Running"] and after["Pid"] == request["pid"]:
            self.kernel_samples.append({"status": "observed", **sample})
        elif (not after["Running"] and after["Status"] == "exited"
              and after["ExitCode"] == 0 and not after["OOMKilled"]):
            self.kernel_samples.append({"status": "unobserved", "state": after, **sample,
                "reason": "publisher exited before the closing Docker process binding"})
        else:
            raise ValueError("Publisher process changed around kernel collection")

    def inspect(self):
        """Bind Docker ownership, image, networking and configured resources."""
        record, = json.loads(self.docker("inspect", self.container_id))
        if not owned_docker_container_matches(record, self.container_id, self.name,
                contract.labels(self.run.token, self.run.procedure),
                self.run.images["publisher"][1].immutable_ref,
                self.image_id):
            raise ValueError("Refusing changed Knative publisher container identity")
        if record["HostConfig"].get("NetworkMode") != "host":
            raise ValueError("Knative publisher network differs")
        resources.docker_policy(record, resources.allocations(self.run.options)["publisher"])
        return record

    def complete(self):
        """Require successful non-OOM completion from this endpoint's exact container."""
        state = self.inspect()["State"]
        if state["Running"]:
            return False
        if state["Status"] != "exited" or state["ExitCode"] != 0 or state["OOMKilled"]:
            raise RuntimeError("Knative publisher failed: " + str(state))
        return True

    def collect(self):
        """Keep actual streams even if final container inspection fails."""
        errors = []
        if self.container_id:
            try:
                self.run.save(self.artifact("final.json"), self.inspect())
            except Exception as error:  # pylint: disable=broad-except
                errors.append(str(error))
            try:
                output, error = self.run.command(self.guest,
                    ("/usr/bin/docker", "--host=unix:///var/run/docker.sock", "--config",
                     self.docker_directory, "logs", self.container_id), streams=True)
                self.run.save(self.artifact("stdout"), output)
                self.run.save(self.artifact("stderr"), error)
            except Exception as error:  # pylint: disable=broad-except
                errors.append(str(error))
        return errors

    def cleanup(self):
        """Remove only this participant's observed resources, preserving create uncertainty."""
        errors = []
        if self.create_attempted and self.container_id is None:
            errors.append("publisher create result uncertain; refusing to adopt by name")
        if self.container_id:
            try:
                self.inspect()
                self.docker("rm", "--force", self.container_id)
            except Exception as error:  # pylint: disable=broad-except
                errors.append(str(error))
        if self.directory_created:
            try:
                self.run.command(self.guest, ("rmdir", "--", self.docker_directory))
            except Exception as error:  # pylint: disable=broad-except
                errors.append("publisher directory: " + str(error))
        return errors
