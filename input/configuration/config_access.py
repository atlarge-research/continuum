"""Read the run and orchestrator projections consumed by QEMU and Ansible."""

from .descriptor_discovery import ModuleKind
from .resolved_experiment import ModuleSelection
from .runtime_receipt import canonical_json


def infra_only(config):
    """Use one common base when the placement has no software to install."""
    try:
        targets = config["domains"]["run"]["targets"]
    except (KeyError, TypeError) as exc:
        raise ValueError("Missing required config path domains.run.targets") from exc
    if not isinstance(targets, list) or not targets or any(
        target not in ("infrastructure", "software", "application") for target in targets
    ):
        raise ValueError("Invalid run targets in domains.run.targets")
    return all(target == "infrastructure" for target in targets)


def _orchestrator(config):
    """Require the exact projection of the selected software owner, including its options."""
    try:
        selected = config["canonical_orchestrator"]
        modules = config["domains"]["software"]["modules"]
    except (KeyError, TypeError) as exc:
        raise ValueError("Missing canonical orchestrator selection or projection") from exc
    if selected is None:
        expected = {"id": "none", "type": "none", "config": {}}
    elif (
        isinstance(selected, ModuleSelection)
        and selected.descriptor.kind == ModuleKind.SOFTWARE
        and selected.descriptor.software_role == "orchestrator"
        and all(isinstance(part, str) and part.strip()
                for part in (selected.id, selected.descriptor.name))
    ):
        expected = {"id": selected.id, "type": selected.descriptor.name,
                    "config": dict(selected.config)}
    else:
        raise ValueError("Invalid canonical orchestrator selection")
    if (not isinstance(modules, list) or len(modules) != 1
        or not isinstance(modules[0], dict) or not isinstance(modules[0].get("config"), dict)
        or canonical_json(modules) != canonical_json([expected])):
        raise ValueError("Projected software differs from the canonical orchestrator selection")
    return expected


def orchestrator_name(config):
    """Return the descriptor name, or none for an unselected orchestrator."""
    return _orchestrator(config)["type"]


def orchestrator_value(config, key):
    """Return the selected orchestrator's required option."""
    options = _orchestrator(config)["config"]
    if key not in options:
        raise ValueError(f"Missing required orchestrator config key '{key}'")
    return options[key]
