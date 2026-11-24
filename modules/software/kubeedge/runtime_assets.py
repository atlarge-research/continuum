"""Immutable linux/amd64 inputs for the selected KubeEdge v1.22.0 cohort."""

from infrastructure.pinned_image_registry import StagedImage
from input.configuration.image_requirements import verified_image_ref
from modules.software.kubernetes.runtime_assets import (
    KubernetesAssets, RuntimeImage, prepare_kubernetes_assets,
)

# /usr/local/bin/edgecore from the pinned installation-package image below;
# verified compressed layer, uncompressed diff-ID and absence of later overrides.
EDGECORE_SHA256 = '196bc1eb6f240bd45336552c69adf8d52798552044a9a3ffe61478a49c032964'

# Role, upstream repository, exact keadm/chart alias, manifest digest, config digest.
# Official release manifests/configs were retrieved and independently hashed.
KUBEEDGE_IMAGES = (
    ('cloudcore', 'docker.io/kubeedge/cloudcore', 'cloudcore:v1.22.0',
     'sha256:cdf058360e9e8e19d3c9ed1727758b7bbc5c8ff0947dec831f5a1c3158f41a22',
     'sha256:43c003caaf0a8139d51c26b53372248b313cac47bf5eec3b2db016244165437d'),
    ('iptables-manager', 'docker.io/kubeedge/iptables-manager', 'iptables-manager:v1.22.0',
     'sha256:269a1e9c96ab92874b8216de8aa3df8580fd994784be8bf671ab8488d27f21f4',
     'sha256:b3865395a5dd9f0f40bdfe9888fede89527b5aa71984be7a280cccf1ab41842b'),
    ('edgecore-installation', 'docker.io/kubeedge/installation-package',
     'installation-package:v1.22.0',
     'sha256:e3d229d57211e6639b5fb5e53475f15f4ad9729de12a262a8a51d840b7cd393a',
     'sha256:2110e1f30a2df67fe50f0910faf9c24baa74ec3fc8f4addd4971dcc8ea2c8f8c'),
    ('mosquitto', 'docker.io/library/eclipse-mosquitto', 'mosquitto:1.6.15',
     'sha256:abc6b06c4b65adca0d1330e6ef58f795c77c22a0229ba8e465014acfaab451b3',
     'sha256:5dade4ce550b85d4a56054bc8d74e72350f46613129145c28dd7fa39ccf2c6be'),
)


def prepare_assets(context):
    """Extend verified stock inputs with the exact four module-owned KubeEdge images."""
    roles = {row[0] for row in KUBEEDGE_IMAGES}
    stock = prepare_kubernetes_assets(
        context.selection, context.targets,
        tuple(row for row in context.images if row.role not in roles),
        context.staged_images, context.forwards, context.flannel_source,
    )
    owner = 'software.module:'+context.selection.id
    expected = context.selection.descriptor.plan_images(
        context.selection, owner, tuple(resource for resource, _guest in context.targets),
        context.actions,
    )
    selected = tuple(row for row in context.images if row.owner == owner)
    if sorted(selected, key=lambda row: row.role) != sorted(expected, key=lambda row: row.role):
        raise ValueError('KubeEdge requires its exact complete planned images')
    staged = {row.local_name: row for row in context.staged_images
              if isinstance(row, StagedImage)}
    if len(staged) != len(context.staged_images):
        raise ValueError('Duplicate or malformed staged KubeEdge images')
    verified = {alias: row.immutable_ref for alias, row in staged.items()}
    images = list(stock.images)
    for declaration in selected:
        if declaration.role not in roles:
            continue
        image = staged.get(declaration.local_name)
        if (image is None or (owner, declaration.role) not in image.bindings
            or image.identity.manifest_digest != declaration.source_manifest_digest
            or image.identity.config_digest != declaration.expected_config_digest
            or image.identity.platform != 'linux/amd64'):
            raise ValueError('Unverified staged KubeEdge image: '+declaration.role)
        immutable = verified_image_ref(selected, verified, stock.authority, owner, declaration.role,
            mapped_repository=context.forwards.registry.destination(declaration))
        images.append(RuntimeImage(declaration.role,
                                   stock.authority+'/'
                                   +context.forwards.registry.destination(declaration),
                                   immutable, image.identity.config_digest,
                                   declaration.target_vm_ids))
    return KubernetesAssets(stock.authority, tuple(images), stock.flannel_manifest,
                            stock.software_repository)
