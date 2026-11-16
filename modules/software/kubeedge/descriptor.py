"""Describe the retained cloud-controller and edge-worker KubeEdge topology."""

from input.configuration.descriptor_discovery import ModuleDescriptor, ModuleKind
from input.configuration.image_requirements import ImageDeclaration
from modules.software.kubernetes.descriptor import DESCRIPTOR as KUBERNETES
from modules.software.kubeedge.runtime_assets import KUBEEDGE_IMAGES
from resource_manager.owned_plan import PlaybookAction


REGISTRY_PLAYBOOK = 'modules/software/kubeedge/registry.yml'
CLUSTER_PLAYBOOK = 'modules/software/kubeedge/cluster.yml'


def _resolve_options(options, path, key):
    resolved = KUBERNETES.resolve_options(options, path, key)
    if (resolved['kube_version'] != 'v1.27.0' or 'image_pins' not in resolved
        or 'cri_profile' in resolved):
        raise ValueError('KubeEdge requires pinned stock v1.27.0 without a custom CRI profile')
    return resolved


def _placement_tags(resources, _options):
    clouds = tuple(vm for vm in resources if vm.tier == 'cloud')
    edges = tuple(vm for vm in resources if vm.tier == 'edge')
    if (len(clouds) != 1 or not 1 <= len(edges) <= 10
        or len(resources) != len(clouds)+len(edges)):
        raise ValueError('KubeEdge requires one cloud controller and one through ten edge workers')
    return {vm.vm_id: {'role': 'controller' if vm.tier == 'cloud' else 'worker'}
            for vm in resources}


def _plan_actions(selection, _resources):
    return tuple(PlaybookAction(path, selection.assigned_vm_ids)
                 for path in (REGISTRY_PLAYBOOK, CLUSTER_PLAYBOOK))


def _plan_images(selection, owner, resources, actions):
    controllers = tuple(vm.vm_id for vm in resources if vm.tier == 'cloud')
    edges = tuple(vm.vm_id for vm in resources if vm.tier == 'edge')
    return KUBERNETES.plan_images(selection, owner, resources, actions) + tuple(
        ImageDeclaration(owner, role, repository+'@'+leaf, alias,
                         controllers if role in {'cloudcore', 'iptables-manager'} else edges,
                         'linux/amd64', config)
        for role, repository, alias, leaf, config in KUBEEDGE_IMAGES
    )


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.SOFTWARE, 'kubeedge', software_role='orchestrator',
    provides=('orchestrator.kubeedge',), resolve_options=_resolve_options,
    placement_tags=_placement_tags, plan_actions=_plan_actions, plan_images=_plan_images,
)
