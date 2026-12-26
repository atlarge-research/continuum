"""Select base-image playbooks for QEMU preparation."""

import logging
import sys

from infrastructure import orchestration_schema
from input.configuration import config_access
from resource_manager.endpoint import endpoint


def _endpoint_runtime_targets_endpoint(config, *, use_planner_snapshot: bool) -> bool:
    if not config_access.has_addon(config, "endpoint_runtime"):
        return False

    if use_planner_snapshot:
        return (
            config_access.software_module_assignment_handoff(config, "endpoint_runtime")[
                "resource_counts_by_tier"
            ].get("endpoint", 0)
            > 0
        )

    return (
        config_access.software_module_resolved_resource_count(
            config,
            "endpoint_runtime",
            tier="endpoint",
        )
        > 0
    )


def build_base_image_playbooks(
    config,
    base_names: list[str],
    *,
    use_planner_snapshot: bool = True,
) -> list[str]:
    """Return unique base-image install playbooks for the selected software modules.

    Args:
        config (dict): Parsed configuration.
        base_names (list[str]): Normalized base image names selected for preparation.

    Returns:
        list[str]: Repo-relative playbooks for base image software installation.
    """
    playbooks: list[str] = []
    rm_module = config["module"].get("resource_manager")

    for base_name in base_names:
        tier = orchestration_schema.tier_from_base_name(base_name)
        if tier is None:
            continue

        if tier == "endpoint":
            if not _endpoint_runtime_targets_endpoint(
                config,
                use_planner_snapshot=use_planner_snapshot,
            ):
                continue
            playbook = endpoint.base_install_playbook(config, tier)
        else:
            if not rm_module or not hasattr(rm_module, "base_install_playbook"):
                logging.error(
                    "Resource manager %s does not define base_install_playbook()",
                    config_access.orchestrator_name(config),
                )
                sys.exit(1)
            playbook = rm_module.base_install_playbook(config, tier)

        if playbook and playbook not in playbooks:
            playbooks.append(playbook)

    return playbooks
