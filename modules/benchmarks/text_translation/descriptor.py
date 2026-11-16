"""Closed inputs and fixed published image pair for maintained translation."""

from input.configuration import benchmark_stage_contract
from input.configuration.descriptor_discovery import (
    CapabilityRequirement, ModuleDescriptor, ModuleKind, resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from modules.benchmarks.image_classification.resources import allocations
from modules.benchmarks.text_translation.fixture import PINS, expected_count
from resource_manager.owned_plan import ModuleInvocation


def _resolve_options(options, path, key):
    resolved = {name: value for name, value in options.items() if name != 'image_pins'}
    benchmark_stage_contract.validate_stage_config_contract(
        'text_translation', resolved, path, key.removesuffix('.config'))
    allocations(resolved)
    expected_count(resolved)
    if resolved['applications_per_worker'] != 1:
        raise ValueError('Translation requires one subscriber per worker')
    pins = resolve_image_pins(options.get('image_pins'), path, key+'.image_pins',
                              {'publisher', 'subscriber'})
    if pins != PINS:
        raise ValueError('Translation requires the predeclared matched published image pair')
    return {**resolved, 'image_pins': pins}


def _plan_actions(selection, resources):
    targets = set(selection.assigned_vm_ids)
    targets.update(vm.vm_id for vm in resources if vm.tier == 'endpoint')
    return (ModuleInvocation(tuple(sorted(targets)), 'capability.endpoint_runtime'),)


def _plan_images(selection, owner, resources, _actions):
    endpoints = tuple(vm.vm_id for vm in resources if vm.tier == 'endpoint')
    workers = tuple(vm.vm_id for vm in resources if vm.tier == 'cloud'
                    and vm.tags.get('role') == 'worker' and vm.vm_id in selection.assigned_vm_ids)
    return tuple(ImageDeclaration(
        owner, role, selection.config['image_pins'][role]['source_ref'],
        'text_translation_'+role+'_en-nl-8aad73b-r1', targets, 'linux/amd64',
        selection.config['image_pins'][role]['config_digest'])
        for role, targets in (('publisher', endpoints), ('subscriber', workers)))


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.BENCHMARK, 'text_translation',
    requires=(CapabilityRequirement('capability.endpoint_runtime', 'participants',
                                    (('tier', 'endpoint'),)),),
    resolve_options=_resolve_options, plan_actions=_plan_actions, plan_images=_plan_images,
)
