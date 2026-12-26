"""KubeEdge base installation and configuration options."""

from input.configuration import config_access
from resource_manager import orchestrator_options


def add_options(config):
    """[INTERFACE] Add config options for this RM module

    Args:
        config (ConfigParser): ConfigParser object

    Returns:
        list(list()): Options to add
    """
    if config_access.orchestrator_name(config) != "kubeedge":
        return None

    return orchestrator_options.kubernetes_common_options(
        orchestrator_options.KUBE_VERSIONS_CURRENT
    )


def verify_options(parser, config):
    """[INTERFACE] Verify config options for this RM module

    Args:
        parser (ArgumentParser): Argparse object
        config (ConfigParser): ConfigParser object
    """
    if config_access.orchestrator_name(config) == "mist":
        parser.error("Standalone edge-tier Mist execution is retired; use explicit paired "
                     "endpoint groups with endpoint_runtime")
    if config_access.orchestrator_name(config) == "kubeedge" and (
        config["infrastructure"]["cloud_nodes"] != 1
        or config["infrastructure"]["edge_nodes"] == 0
        or config["infrastructure"]["endpoint_nodes"] < 0
    ):
        parser.error("ERROR: KubeEdge requires #clouds=1, #edges>=1, #endpoints>=0")

    if config["infrastructure"]["endpoint_nodes"] % config["infrastructure"]["edge_nodes"] != 0:
        parser.error("ERROR: KubeEdge requires #edges %% #endpoints == 0")


def base_install_playbook(config, tier):
    """[INTERFACE] Return KubeEdge base-install playbook for a tier.

    Args:
        config (dict): Parsed configuration.
        tier (str): VM tier selector.

    Returns:
        str | None: KubeEdge base-install playbook for cloud/edge tiers, else None.
    """
    if tier not in ("cloud", "edge"):
        return None

    if config_access.orchestrator_name(config) == "kubeedge":
        return "playbooks/resource_manager/kubeedge_base_install.yml"

    return None
