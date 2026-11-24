"""Runtime module loading and constant wiring helpers."""

import getpass
import importlib
import os
import socket as socket_lib
import sys

from input.configuration import config_access


def reject_retired_mist(parser, config):
    """Reject executable legacy Mist selections without importing runtime modules."""
    modules = config.get("domains", {}).get("software", {}).get("modules", ())
    if (config.get("benchmark", {}).get("resource_manager") == "mist"
            or any(module.get("type") == "mist" for module in modules)):
        parser.error("Standalone edge-tier Mist execution is retired; use explicit paired "
                     "endpoint groups with endpoint_runtime")


def _needs_local_registry(config):
    """Return whether runtime constants must include the local registry endpoint."""
    if not config_access.infra_only(config):
        return True
    return (
        config_access.prepare_for_resume_enabled(config)
        and bool(config.get("module", {}).get("resource_manager"))
    )


def _should_load_resource_manager(config):
    """Return whether bootstrap should import the configured resource-manager module."""
    if not config_access.infra_only(config):
        return True
    return config_access.prepare_for_resume_enabled(config)


def _reject_unsupported_multi_stage_pipeline(parser, config):
    """Reject application pipelines that the runtime cannot execute completely."""
    try:
        if not config_access.runs_application(config):
            return
        pipeline = config_access.benchmark_pipeline(config)
    except ValueError as exc:
        parser.error("ERROR: %s" % (exc,))

    if len(pipeline) > 1:
        parser.error(
            "ERROR: domains.benchmark.pipeline must contain exactly one executable stage; "
            "ordered multi-stage execution is not supported (found %s stages)"
            % (len(pipeline),)
        )


def load_provider(parser, provider):
    """Load the current provider only after rejecting deferred or unknown inputs."""
    if provider in ("aws", "gcp", "baremetal"):
        parser.error(f"Provider {provider} is deferred; use qemu for this release")
    if provider != "qemu":
        parser.error("ERROR: Given provider %s does not have an implementation" % (provider,))

    sys.path.append(os.path.abspath(".."))
    return importlib.import_module("infrastructure.qemu.qemu")


def dynamic_import(parser, config):
    """Find implementation modules for provider, orchestrator, and application."""
    reject_retired_mist(parser, config)
    _reject_unsupported_multi_stage_pipeline(parser, config)

    config["module"] = {
        "provider": load_provider(parser, config["infrastructure"]["provider"]),
        "resource_manager": False,
        "application": False,
    }

    try:
        load_resource_manager = _should_load_resource_manager(config)
    except ValueError as exc:
        parser.error("ERROR: %s" % (exc,))

    orchestrator_name = None
    if load_resource_manager:
        try:
            orchestrator_name = config_access.orchestrator_name(config)
        except ValueError as exc:
            parser.error("ERROR: %s" % (exc,))

    if orchestrator_name and orchestrator_name != "none":
        dirs = list(os.walk("./resource_manager"))[0][1]
        dirs = [d for d in dirs if d[0] != "_"]
        if orchestrator_name in dirs:
            config["module"]["resource_manager"] = importlib.import_module(
                "resource_manager.%s.%s" % ((orchestrator_name,) * 2)
            )
        else:
            parser.error(
                "ERROR: Given resource manager %s does not have an implementation"
                % (orchestrator_name,)
            )

    if config_access.runs_application(config):
        application_name = config_access.benchmark_primary_stage_type(config)
        dirs = list(os.walk("./application"))[0][1]
        dirs = [d for d in dirs if d[0] != "_"]
        if application_name in dirs:
            config["module"]["application"] = importlib.import_module(
                "application.%s.%s" % ((application_name,) * 2)
            )
            config["module"]["application"].set_container_location(config)


def add_constants(parser, config, socket_module=socket_lib):
    """Add runtime constants to the config dict."""
    config["home"] = str(os.getenv("HOME"))
    config["base"] = str(os.path.dirname(os.path.realpath(__file__)))
    config["base"] = config["base"].rsplit("/", 2)[0]
    config["username"] = getpass.getuser()
    base_path = config.get("infrastructure", {}).get("base_path", config["home"])
    base_path = os.path.expanduser(base_path)
    config["ssh_key"] = os.path.join(base_path, ".continuum", "ssh", "id_rsa_continuum")
    config["ssh_known_hosts_file"] = os.path.join(base_path, ".continuum", "ssh", "known_hosts")
    config["postfixIP_lower"] = 2
    config["postfixIP_upper"] = 252

    try:
        needs_local_registry = _needs_local_registry(config)
    except ValueError as exc:
        parser.error("ERROR: %s" % (exc,))

    if needs_local_registry:
        try:
            with socket_module.socket(socket_module.AF_INET, socket_module.SOCK_DGRAM) as sock:
                sock.connect(("8.8.8.8", 80))
                host_ip = sock.getsockname()[0]
        except (socket_module.gaierror, OSError) as e:
            parser.error("Could not get host ip with error: %s" % (e,))

        config["registry"] = host_ip + ":5000"
