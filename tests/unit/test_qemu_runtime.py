"""Offline coverage of the local canonical QEMU runtime boundary."""

from dataclasses import replace
from contextlib import contextmanager
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import pwd
import shlex
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch
from uuid import UUID
from xml.etree import ElementTree

import yaml

from input.configuration import resolved_lock
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.descriptor_discovery import ModuleKind, discover_modules
from input.configuration.resolved_experiment import (
    EndpointPair, Infrastructure, LinkProfile, ModuleSelection, Network, ProviderSelection, ResolvedExperiment,
    Resource, Run, Selector, SourceIdentity, VmSpec, freeze,
)
from input.configuration.resolved_lock import prepare_lock, write_lock
from modules.benchmarks.image_classification.descriptor import DESCRIPTOR as BENCHMARK
from modules.infrastructure.qemu import runtime
from modules.infrastructure.qemu.python_bootstrap import cache_identity
from modules.infrastructure.qemu.deployment_state import record_infrastructure, write_state
from modules.infrastructure.qemu.descriptor import DESCRIPTOR
from modules.infrastructure.qemu.placement import HostCapacity
from modules.software.endpoint_runtime.descriptor import DESCRIPTOR as ENDPOINT
from modules.software.kubernetes.descriptor import DESCRIPTOR as KUBERNETES
from modules.software.kubernetes.runtime import base_recipe as kubernetes_base_recipe
from modules.software.observability.descriptor import DESCRIPTOR as OBSERVABILITY
from tests.unit.pilot_fixtures import pilot_case, successful_play


_COMMON = "playbooks/infrastructure/common_base_install.yml"


def _recipe(playbooks, variables):
    if playbooks and _COMMON not in playbooks:
        playbooks = (*playbooks, _COMMON)
    return runtime.qemu.BaseRecipe(playbooks, {**cache_identity(), **variables})


def _experiment(base_path):
    resources = (
        Resource(1, "controller", "cloud", 0, VmSpec(2, 2.0, 1.0, 0.0, 0.0),
                 freeze({"role": "controller"})),
        Resource(2, "worker", "cloud", 0, VmSpec(3, 3.0, 0.5, 1.25, 0.0), freeze({})),
    )
    return ResolvedExperiment(
        Run(("infrastructure",), "missing", False, None),
        Infrastructure((), resources, Network(False, "", freeze({}))),
        ProviderSelection(DESCRIPTOR, freeze({
            "base_path": str(base_path), "cpu_pin": False, "delete_on_exit": True,
            "external_physical_machines": [], "netperf": False,
            "ip": {"prefix": "192.168", "middle": 100, "middle_base": 90},
        })),
        (), None, (), (),
    )


class QemuRuntimeTests(unittest.TestCase):
    def test_explicit_local_placement_reaches_runtime_and_partial_mapping_fails(self):
        """Local planning consumes exact ownership without enabling remote execution."""
        experiment = _experiment(Path('/private/explicit-placement'))
        options = dict(experiment.provider.config)
        options['placement'] = {'1': 'local', '2': 'local'}
        experiment = replace(experiment, provider=replace(experiment.provider,
                                                          config=freeze(options)))
        launch = runtime.plan(experiment, (HostCapacity('local', (0, 1, 2, 3)),),
                              repo_root=Path(__file__).resolve().parents[2], username='alice')
        self.assertEqual([guest.placement.owner_id for guest in launch.guests], ['local', 'local'])
        options['placement'] = {'1': 'local'}
        experiment = replace(experiment, provider=replace(experiment.provider,
                                                          config=freeze(options)))
        with self.assertRaisesRegex(ValueError, 'placement.*every VM'):
            runtime.plan(experiment, (HostCapacity('local', (0, 1, 2, 3)),),
                         repo_root=Path(__file__).resolve().parents[2], username='alice')
        options['external_physical_machines'] = ['matthijs@node3']
        options['placement'] = {'1': 'local', '2': 'matthijs@node3'}
        experiment = replace(experiment, provider=replace(experiment.provider,
                                                          config=freeze(options)))
        with patch.object(runtime, 'admit_hosts') as admit, self.assertRaisesRegex(
            ValueError, 'remote host admission'
        ):
            runtime.prepare(experiment, repo_root=Path(__file__).resolve().parents[2])
        admit.assert_not_called()

    def test_two_owner_plan_keeps_unique_base_slots_and_global_addresses(self):
        """One coordinator plans explicit remote ownership without remote filesystem reads."""
        experiment = _experiment(Path('/private/multi-owner'))
        options = dict(experiment.provider.config)
        options.update(external_physical_machines=['alice@worker'],
                       placement={'1': 'local', '2': 'alice@worker'})
        experiment = replace(experiment, provider=replace(experiment.provider,
                                                          config=freeze(options)))
        launch = runtime.plan(experiment, (HostCapacity('local', (0, 1, 2, 3)),
                                           HostCapacity('alice@worker', (8, 10, 12, 14))),
                              repo_root=Path(__file__).resolve().parents[2], username='alice')
        self.assertEqual([owner.name for owner in launch.owners], ['local', 'alice@worker'])
        self.assertEqual([guest.placement.owner_id for guest in launch.guests],
                         ['local', 'alice@worker'])
        self.assertEqual([owner.base_names for owner in launch.owners],
                         [['base0_alice'], ['base1_alice']])
        self.assertEqual(set(launch.config['qemu_base_recipes']), {'base0_alice', 'base1_alice'})
        self.assertEqual(launch.addresses, {'192.168.100.2', '192.168.100.3',
                                            '192.168.90.2', '192.168.90.3'})

    def test_two_owner_lifecycle_checks_each_inventory_and_tears_down_each_binding(self):
        experiment = _experiment(Path('/private/multi-owner'))
        options = {**experiment.provider.config, 'external_physical_machines': ['alice@worker'],
                   'placement': {'1': 'local', '2': 'alice@worker'}}
        experiment = replace(experiment, provider=replace(experiment.provider,
                                                          config=freeze(options)))
        admission = runtime.OwnerAdmission('alice@worker', 1004, 'b' * 32,
                                            Path('/actual/worker-root'), 64055)
        launch = runtime.plan(experiment, (HostCapacity('local', (0, 1, 2, 3)),
                                           HostCapacity('alice@worker', (8, 10, 12, 14))),
                              repo_root=Path(__file__).resolve().parents[2], username='alice',
                              owner_admissions=(admission,))
        domains = tuple(runtime.qemu.BoundDomain(
            guest.placement.owner_id, str(UUID(int=index + 1)), guest.name,
            tuple(str(Path('/private/multi-owner/.continuum/images') / filename)
                  for filename in (guest.name + '.qcow2', 'user_data_' + guest.name + '.img')),
        ) for index, guest in enumerate(launch.guests))

        def bind(_config, owner, _baseline):
            return tuple(domain for domain in domains if domain.owner_id == owner.name), ()

        lease = Mock()
        lease.__enter__ = Mock(return_value=lease)
        lease.__exit__ = Mock(return_value=False)
        with (patch.object(runtime, 'inspect', return_value=frozenset()) as local,
              patch.object(runtime, '_inspect_network') as network,
              patch.object(runtime.qemu, 'inspect_fresh_start', return_value=frozenset()) as worker,
              patch.object(runtime, 'account_guard') as guard,
              patch.object(runtime.host_transport, 'OwnerLease', return_value=lease),
              patch.object(runtime.host_transport, 'query') as query,
              patch.object(runtime, '_create_workspace') as create,
              patch.object(runtime.qemu, 'start') as start,
              patch.object(runtime.qemu, 'bind_new_domains', side_effect=bind),
              patch.object(runtime, '_verify_guest_ssh'),
              patch.object(runtime.qemu, 'destroy_bound_domains') as destroy,
              patch.object(runtime.qemu, 'scrub_unattached_seeds') as scrub):
            worker.side_effect = RuntimeError('worker unreachable')
            with self.assertRaisesRegex(RuntimeError, 'worker unreachable'):
                with runtime.deploy(launch, base_installer=Mock(), **_deployment_options(launch)):
                    self.fail('Launched despite a failed worker inventory')
            local.assert_called_once()
            guard.assert_not_called()
            create.assert_not_called()
            start.assert_not_called()
            destroy.assert_not_called()
            scrub.assert_not_called()
            self.assertEqual([item.args[2] for item in query.call_args_list], ['inspect'])

            worker.side_effect = None
            query.reset_mock()
            with runtime.deploy(launch, base_installer=Mock(), **_deployment_options(launch)) as live:
                self.assertEqual(tuple(row.owner_id for row in live.owners),
                                 ('local', 'alice@worker'))
                self.assertEqual(tuple(row.owner_id for row in live.bindings),
                                 ('local', 'alice@worker'))
                live.guard_check()
            self.assertEqual(start.call_args.args[1], launch.owners)
            self.assertEqual([item.args[1] for item in destroy.call_args_list], list(launch.owners))
            self.assertEqual([item.args[2] for item in destroy.call_args_list],
                             [(domains[0],), (domains[1],)])
            self.assertEqual(scrub.call_count, 2)
            self.assertEqual([item.args[2] for item in query.call_args_list],
                             ['inspect', 'inspect', 'create'])
            self.assertEqual(network.call_args.args[0].owner.name, 'alice@worker')
            self.assertEqual(frozenset(network.call_args.args[3]),
                             {'192.168.100.3', '192.168.90.3'})
        self.assertNotIn('_qemu_guard_check', launch.config)

    def test_teardown_attempts_other_owner_after_first_owner_is_inaccessible(self):
        launch = _phase_launch()
        other = runtime.Machine('operator@worker', False)
        launch = replace(launch, workers=(other,))
        failure = RuntimeError('first owner connection lost')
        with (patch.object(runtime.qemu, 'destroy_bound_domains',
                           side_effect=[failure, None]) as destroy,
              patch.object(runtime.qemu, 'scrub_unattached_seeds') as scrub):
            with self.assertRaises(RuntimeError) as raised:
                runtime._teardown_owners(launch, ())
        self.assertIs(raised.exception, failure)
        self.assertEqual(destroy.call_count, 2)
        self.assertEqual(scrub.call_count, 2)

    def test_public_endpoint_pairs_reach_plan_and_prepare_without_an_override(self):
        experiment = _experiment(Path('/private/paired-link-allocation'))
        first, second = experiment.infrastructure.resources
        forward = LinkProfile(7.5, 0, 7.5)
        reverse = LinkProfile(12, 1, 5)
        experiment = replace(experiment, infrastructure=replace(
            experiment.infrastructure,
            resources=(replace(first, tier='endpoint', tags=freeze({})),
                       replace(second, tier='endpoint')),
            network=Network(True, '4g', freeze({}), (EndpointPair(1, 2, forward, reverse),)),
        ))
        capacity = (HostCapacity('local', tuple(range(8))),)
        repository = Path(__file__).resolve().parents[2]
        planned = runtime.plan(experiment, capacity, repo_root=repository, username='operator')
        with patch.object(runtime, 'admit_hosts', return_value=capacity):
            prepared = runtime.prepare(experiment, repo_root=repository)
        for launch in (planned, prepared):
            self.assertEqual(
                [(link.source.vm_id, link.target.vm_id, link.profile) for link in launch.links],
                [(1, 2, forward), (2, 1, reverse)],
            )

    def test_fresh_static_4g_plan_is_explicit_and_retained_shaping_is_rejected(self):
        experiment = _experiment(Path("/private/link-allocation"))
        experiment = replace(experiment, infrastructure=replace(
            experiment.infrastructure, network=Network(True, "4g", freeze({})),
        ))
        launch = runtime.plan(
            experiment, (HostCapacity("local", tuple(range(8))),),
            repo_root=Path(__file__).resolve().parents[2], username="operator",
            base_recipes={},
        )
        self.assertEqual(len(launch.links), 2)
        for prior, targets in (("infrastructure", ("software",)), ("software", ("software",))):
            retained = replace(experiment, run=replace(
                experiment.run, required_prior_phase=prior, targets=targets,
            ))
            with self.subTest(prior=prior), self.assertRaisesRegex(ValueError, "retained.*network"):
                with runtime.admit_retained(
                    SimpleNamespace(experiment=retained), (), repo_root="/tmp", reserved_ips=(),
                ):
                    self.fail("unsupported shaped admission must fail before host inspection")

    def test_cri_profile_fingerprint_uses_existing_base_contract_without_activation(self):
        """Existing QEMU source admission accepts scalar identity without reading profile bytes."""
        from modules.software.kubernetes.runtime import base_recipe
        repository = Path(__file__).resolve().parents[2]
        experiment = _with_kubernetes(_experiment(Path("/private/allocation")))
        selection = experiment.software[0]
        option = {"schema_version": 1, "manifest": "/missing/profile.json", "sha256": "a" * 64}
        selection = replace(selection, config={**selection.config, "cri_profile": option})
        recipe = base_recipe(selection, "127.0.0.1:5000")
        launch = runtime.plan(
            experiment, (HostCapacity("local", tuple(range(8))),), repo_root=repository,
            username="operator", base_recipes={selection.id: _recipe(
                recipe.playbooks, dict(recipe.variables))},
        )
        slot = launch.config["qemu_base_recipes"][launch.owner.base_names[0]]
        self.assertEqual(slot.variables["continuum_cri_profile_fingerprint"], "a" * 64)
        closure = runtime.qemu.validate_base_recipe_sources(
            launch.config, _recipe(recipe.playbooks, dict(recipe.variables)))
        self.assertNotIn("/missing/profile.json", closure)
        self.assertNotIn("rm_containerd_setup_profile", slot.variables)
        metadata = runtime.qemu._expected_base_image_metadata(
            launch.config, (launch.owner,), launch.owner.base_names[0], timezone="Etc/UTC")
        self.assertEqual(metadata["base_recipe_inputs"]["canonical_variables"][
            "continuum_cri_profile_fingerprint"], "a" * 64)

    def setUp(self):
        physical = patch.object(runtime.ansible, 'admit_physical_python', return_value={})
        physical.start()
        self.addCleanup(physical.stop)

    def test_physical_rejection_precedes_canonical_workspace(self):
        launch = _phase_launch()
        with (
            patch.object(runtime, 'inspect', return_value=frozenset()),
            patch.object(runtime, 'account_guard'),
            patch.object(runtime.ansible, 'admit_physical_python',
                         side_effect=ValueError('physical identity changed')),
            patch.object(runtime, '_create_workspace') as workspace,
            patch.object(runtime.qemu, 'start') as start,
        ):
            with self.assertRaisesRegex(ValueError, 'physical identity changed'):
                with runtime.deploy(launch, base_installer=Mock(),
                                    **_deployment_options(launch)):
                    self.fail('physical failure reached deployment')
        workspace.assert_not_called()
        start.assert_not_called()

    def test_common_only_preparation_always_admits_physical_python(self):
        repository = Path(__file__).resolve().parents[2]
        experiment = _experiment(Path('/private/allocation'))
        proofs = {'local': Mock()}
        with (
            patch.object(runtime, 'admit_hosts', return_value=(HostCapacity('local', (1, 2, 3, 4)),)),
            patch.object(runtime.ansible, 'admit_physical_python', return_value=proofs) as admit,
        ):
            launch = runtime.prepare(experiment, repo_root=repository)
        admit.assert_called_once_with(launch.config, (launch.owner,))
        self.assertIs(launch.config['physical_python_proofs'], proofs)
        self.assertTrue(all(recipe.playbooks == (_COMMON,)
                            for recipe in launch.config['qemu_base_recipes'].values()))

    def test_core_common_default_covers_actual_shared_generic_base(self):
        """Cold infrastructure uses its real shared slot and qualified core sources."""
        experiment = _experiment(Path('/private/allocation'))
        first, second = experiment.infrastructure.resources
        experiment = replace(experiment, infrastructure=replace(
            experiment.infrastructure, resources=(first, replace(second, tier='edge')),
        ))
        repo = Path(__file__).resolve().parents[2]
        self.assertEqual(runtime.validate_request(experiment, repo_root=repo), {})
        launch = runtime.plan(experiment, (HostCapacity('local', (1, 2, 3, 4)),),
                              repo_root=repo, username='operator')
        self.assertEqual(launch.owner.base_names, ['base0_operator'])
        recipe = launch.config['qemu_base_recipes']['base0_operator']
        self.assertEqual(recipe.playbooks, (_COMMON,))
        for key, value in cache_identity().items():
            self.assertEqual(recipe.variables[key], value)
        metadata = runtime.qemu._expected_base_image_metadata(
            launch.config, (launch.owner,), 'base0_operator', timezone='Etc/UTC',
        )
        self.assertIn(_COMMON, {x['path'] for x in metadata['base_install_fingerprints']})
        self.assertNotIn("pinned_guest_seed_policy", metadata["base_recipe_inputs"])
        self.assertEqual(metadata["base_recipe_inputs"]["legacy_guest_seed_policy"], 3)

    def test_core_default_sources_reject_before_host_admission(self):
        with _installed_base_fixture() as (root, _experiment_value, _prepared, _recipes):
            task = root / 'roles/infrastructure/netperf/tasks/main.yml'
            task.write_text('- example.unqualified.action: {}\n')
            with patch.object(runtime, 'admit_hosts') as admit:
                with self.assertRaisesRegex(ValueError, 'action'):
                    runtime.prepare(_experiment(root / 'allocation'), repo_root=root)
            admit.assert_not_called()

    def test_common_default_covers_uncontributed_software_tier_and_cache_sources(self):
        with _installed_base_fixture() as (root, experiment, _prepared, recipes):
            endpoint = replace(experiment.infrastructure.resources[1], vm_id=3,
                               cluster_id='endpoint', tier='endpoint')
            experiment = replace(experiment, infrastructure=replace(
                experiment.infrastructure,
                resources=(*experiment.infrastructure.resources, endpoint),
            ))
            launch = runtime.plan(experiment, (HostCapacity('local', tuple(range(8))),),
                                  repo_root=root, username='operator', base_recipes=recipes)
            for name, recipe in launch.config['qemu_base_recipes'].items():
                if name.startswith('base_endpoint_'):
                    self.assertEqual(recipe.playbooks, (_COMMON,))
                else:
                    self.assertEqual(recipe.playbooks, recipes['new-owner'].playbooks)
            name = launch.owner.base_names[-1]
            def metadata():
                return runtime.qemu._expected_base_image_metadata(
                    launch.config, (launch.owner,), name, timezone='Etc/UTC',
                )
            before = metadata()
            source = root / _COMMON
            source.write_text(source.read_text() + '\n# common source revision\n')
            self.assertNotEqual(before['base_install_fingerprints'],
                                metadata()['base_install_fingerprints'])

    def test_run_forwards_installer_and_missing_required_installer_precedes_effects(self):
        launch = runtime.plan(_experiment(Path('/private/allocation')),
                              (HostCapacity('local', (1, 2, 3, 4)),),
                              repo_root=Path(__file__).resolve().parents[2], username='operator')
        installer = Mock()
        with patch.object(runtime, 'deploy') as deploy:
            deploy.return_value.__enter__.return_value.domains = ('owned',)
            self.assertEqual(runtime.run(launch, bridge='br0', gateway='192.168.0.1',
                                         reserved_ips=launch.addresses, libvirt_uid=999,
                                         base_installer=installer), ('owned',))
            self.assertIs(deploy.call_args.kwargs['base_installer'], installer)
        with patch.object(runtime, 'inspect') as inspect, patch.object(runtime.qemu, 'start') as start:
            with self.assertRaisesRegex(ValueError, 'scoped base installer'):
                runtime.run(launch, bridge='br0', gateway='192.168.0.1',
                            reserved_ips=launch.addresses, libvirt_uid=999)
            inspect.assert_not_called()
            start.assert_not_called()

    def test_template_dependencies_fail_before_hosts_and_cache_fingerprinting(self):
        """Selected template bytes cannot read additional unaccounted controller sources."""
        with _installed_base_fixture() as (root, experiment, _prepared, recipes):
            task = root / "roles/resource_manager/edge_base/tasks/main.yml"
            source = task.parent.parent / "templates/main.j2"
            source.parent.mkdir()
            task.write_text("- ansible.builtin.template: {src: main.j2, dest: /tmp/config}\n")
            source.write_text("release={{ release_channel | default('qualified') }}\n")
            launch = runtime.plan(
                experiment,
                (HostCapacity("local", (1, 2, 3, 4, 5)),),
                repo_root=root,
                username="operator",
                base_recipes=recipes,
            )

            def metadata():
                return runtime.qemu._expected_base_image_metadata(
                    launch.config,
                    (launch.owner,),
                    launch.owner.base_names[0],
                    timezone="Etc/UTC",
                )

            before = metadata()
            self.assertIn(
                "roles/resource_manager/edge_base/templates/main.j2",
                {row["path"] for row in before["base_install_fingerprints"]},
            )
            source.write_text("changed={{ release_channel }}\n")
            self.assertNotEqual(
                before["base_install_fingerprints"], metadata()["base_install_fingerprints"]
            )
            dependencies = (
                "{{ lookup('file', '/outside-unfingerprinted') }}",
                "{{ query('file', '/outside-unfingerprinted') }}",
                "{{ q('file', '/outside-unfingerprinted') }}",
                "{% include 'other.j2' %}",
                "{% import 'other.j2' as other %}",
                "{% from 'other.j2' import thing %}",
                "{% extends 'other.j2' %}",
                "{%-\n include 'other.j2' -%}",
                "{%+ import 'other.j2' as other +%}",
                "#jinja2: block_start_string:'<%', block_end_string:'%>'\n<% include 'other' %>",
            )
            with patch.object(runtime, "admit_hosts") as admit:
                for content in dependencies:
                    source.write_text(content)
                    with self.subTest(content=content):
                        with self.assertRaisesRegex(ValueError, "template|lookup"):
                            runtime.prepare(experiment, repo_root=root, base_recipes=recipes)
                        with self.assertRaisesRegex(ValueError, "template|lookup"):
                            metadata()
            admit.assert_not_called()

    def test_template_syntax_and_source_argument_overrides_are_not_unaccounted_inputs(self):
        with _installed_base_fixture() as (root, experiment, _prepared, recipes):
            task = root / "roles/resource_manager/edge_base/tasks/main.yml"
            source = task.parent.parent / "templates/main.j2"
            source.parent.mkdir()
            source.write_text("<% include 'outside' %>\n{{ release_channel }}\n")
            for extra in (
                "    block_start_string: '<%'\n    block_end_string: '%>'\n",
                "    variable_start_string: '[['\n    variable_end_string: ']]'\n",
                "  args: {block_start_string: '<%', block_end_string: '%>'}\n",
                "  args: {src: other.j2}\n",
                "    remote_src: true\n",
            ):
                task.write_text(
                    "- ansible.builtin.template:\n    src: main.j2\n" "    dest: /tmp/config\n" + extra
                )
                with self.subTest(extra=extra), patch.object(runtime, "admit_hosts") as admit:
                    with self.assertRaisesRegex(ValueError, "template|arguments"):
                        runtime.prepare(experiment, repo_root=root, base_recipes=recipes)
                    admit.assert_not_called()
            artifact = root / "admitted-copy-input"
            artifact.write_text("{{ lookup('file', '/outside-unfingerprinted') }}\n")
            for role_name, variable in (
                ("containerd_setup", "rm_containerd_setup_config_src"),
                ("k8s_binary_override", "rm_k8s_binary_override_tarball_path"),
            ):
                role = root / "roles/resource_manager" / role_name
                (role / "tasks").mkdir(parents=True)
                (role / "defaults").mkdir()
                (role / "defaults/main.yml").write_text("{}\n")
                play = root / "playbooks/edge_play.yml"
                play.write_text(f"- hosts: base_cloud:base_edge\n  roles: [{role_name}]\n")
                recipe = recipes["new-owner"]
                admitted = {
                    "new-owner": runtime.qemu.BaseRecipe(
                        recipe.playbooks,
                        {**recipe.variables, variable: str(artifact)},
                    )
                }
                selected_task = role / "tasks/main.yml"
                for action in ("copy", "template"):
                    selected_task.write_text(
                        f"- ansible.builtin.{action}:\n"
                        f"    src: '{{{{ {variable} }}}}'\n"
                        "    dest: /tmp/config\n"
                    )
                    with self.subTest(role=role_name, action=action):
                        if action == "copy":
                            runtime.validate_request(experiment, repo_root=root, base_recipes=admitted)
                        else:
                            with self.assertRaisesRegex(ValueError, "literal|template"):
                                runtime.validate_request(
                                    experiment, repo_root=root, base_recipes=admitted
                                )
                            with patch.object(runtime, "admit_hosts") as admit:
                                with self.assertRaisesRegex(ValueError, "literal|template"):
                                    runtime.prepare(experiment, repo_root=root, base_recipes=admitted)
                                admit.assert_not_called()

    def test_unaccounted_action_implementations_fail_pure_source_admission(self):
        with _installed_base_fixture() as (root, experiment, _prepared, recipes):
            task = root / "roles/resource_manager/edge_base/tasks/main.yml"
            for name in (
                "example_untracked_action",
                "example.untracked_collection.action",
                "ansible.legacy.example_untracked_action",
                "ansible.posix.untracked",
                "community.general.untracked",
                "ansible.builtin.apt_repo",
                "ansible.builtin.example_untracked_action",
            ):
                task.write_text(f"- {name}: {{value: fixture}}\n")
                with self.subTest(name=name), patch.object(runtime, "admit_hosts") as admit:
                    with self.assertRaisesRegex(ValueError, "action"):
                        runtime.prepare(experiment, repo_root=root, base_recipes=recipes)
                    admit.assert_not_called()
            for name in (
                "debug",
                "ansible.builtin.debug",
                "ansible.builtin.package",
                "ansible.posix.sysctl",
                "community.general.modprobe",
                "community.general.alternatives",
            ):
                task.write_text(f"- {name}: {{value: fixture}}\n")
                runtime.validate_request(experiment, repo_root=root, base_recipes=recipes)

    def test_local_plugin_search_paths_cannot_shadow_bound_base_actions(self):
        with _installed_base_fixture() as (root, experiment, _prepared, recipes):
            launch = runtime.plan(
                experiment,
                (HostCapacity("local", (1, 2, 3, 4, 5)),),
                repo_root=root,
                username="operator",
                base_recipes=recipes,
            )
            parents = (root, root / "playbooks", root / "roles/resource_manager/edge_base")
            for parent in parents:
                for name in (
                    "library",
                    "action_plugins",
                    "lookup_plugins",
                    "filter_plugins",
                    "module_utils",
                    "test_plugins",
                    "collections/ansible_collections",
                ):
                    directory = parent / name
                    directory.mkdir(parents=True)
                    (directory / "untracked.py").write_text("raise AssertionError('never load')\n")
                    try:
                        with self.subTest(parent=parent, name=name), patch.object(
                            runtime, "admit_hosts"
                        ) as admit:
                            with self.assertRaisesRegex(ValueError, "plugin|collection"):
                                runtime.prepare(experiment, repo_root=root, base_recipes=recipes)
                            with self.assertRaisesRegex(ValueError, "plugin|collection"):
                                runtime.qemu._expected_base_image_metadata(
                                    launch.config,
                                    (launch.owner,),
                                    launch.owner.base_names[0],
                                    timezone="Etc/UTC",
                                )
                            admit.assert_not_called()
                    finally:
                        shutil.rmtree(directory)
            link = root / "action_plugins"
            link.symlink_to(root / "absent-plugin-directory", target_is_directory=True)
            with patch.object(runtime, "admit_hosts") as admit:
                with self.assertRaisesRegex(ValueError, "plugin"):
                    runtime.prepare(experiment, repo_root=root, base_recipes=recipes)
                admit.assert_not_called()

    def test_collection_directives_cannot_redirect_supported_short_actions(self):
        with _installed_base_fixture() as (root, experiment, _prepared, recipes):
            task = root / "roles/resource_manager/edge_base/tasks/main.yml"
            play = root / "playbooks/edge_play.yml"
            original_play = play.read_text()
            cases = (
                (task, "- debug: {msg: fixture}\n  collections: [example.untracked]\n"),
                (task, "- block:\n    - debug: {msg: fixture}\n  collections: [example.untracked]\n"),
                (
                    play,
                    "- hosts: base_cloud:base_edge\n  collections: [example.untracked]\n"
                    "  roles: [edge_base]\n",
                ),
                (
                    play,
                    "- hosts: base_cloud:base_edge\n  roles:\n    - role: edge_base\n"
                    "      collections: [example.untracked]\n",
                ),
                (
                    root / "roles/resource_manager/edge_base/meta/main.yml",
                    "dependencies: [edge_dependency]\ncollections: [example.untracked]\n",
                ),
            )
            for path, content in cases:
                task.write_text("- debug: {msg: fixture}\n")
                play.write_text(original_play)
                path.write_text(content)
                with self.subTest(path=path, content=content), patch.object(
                    runtime, "admit_hosts"
                ) as admit:
                    with self.assertRaisesRegex(ValueError, "collection|scope|role parameters"):
                        runtime.prepare(experiment, repo_root=root, base_recipes=recipes)
                    admit.assert_not_called()

    def test_installed_unknown_orchestrator_owns_cloud_edge_base_contract(self):
        from infrastructure import ansible
        from modules import pilot_execution
        with _installed_base_fixture() as (root, experiment, prepared, recipes):
            launch = runtime.plan(
                experiment, (HostCapacity("local", (1, 2, 3, 4, 5)),),
                repo_root=root, username="operator", base_recipes=recipes,
            )
            self.assertIs(launch.config["canonical_orchestrator"], experiment.software[0])
            self.assertEqual(launch.config["domains"]["software"]["modules"], [{
                "id": "new-owner", "type": "edge_stack",
                "config": {"release_channel": "qualified"},
            }])
            self.assertEqual(len(launch.guests), 2)
            names = launch.owner.base_names
            self.assertEqual(len(names), 2)
            self.assertTrue(all("edge_stack" in name for name in names))
            Path(launch.config["tmp_dir"]).mkdir(parents=True)
            ansible.create_inventory_vm(launch.config, (launch.owner,), placement_backed=True)
            inventory = (Path(launch.config["tmp_dir"]) / "inventory_vms").read_text()
            for tier in ("cloud", "edge"):
                section = inventory.split(f"[base_{tier}]\n")[1].split("\n[")[0]
                self.assertEqual([line.split()[0] for line in section.splitlines()
                                  if line.startswith("base_")],
                                 [name for name in names if name.startswith(f"base_{tier}_")])
            self.assertNotIn("kubeversion", inventory)
            ansible.generate_group_vars(launch.config, (launch.owner,), root / "inventory")
            group = yaml.safe_load((root / "inventory/group_vars/all.yml").read_bytes())
            self.assertEqual(group["continuum_resource_manager_type"], "edge_stack")
            self.assertFalse(any("kubeversion" in key for key in group))
            metadata = runtime.qemu._expected_base_image_metadata(
                launch.config, (launch.owner,), names[0], timezone="Etc/UTC",
            )
            paths = {item["path"] for item in metadata["base_install_fingerprints"]}
            for source in ("roles/resource_manager/edge_base/meta/main.yml",
                           "roles/resource_manager/edge_base/tasks/configure.yml",
                           "roles/resource_manager/edge_base/files/payload.txt",
                           "playbooks/edge_play.yml", "playbooks/edge_vars.yml",
                           "roles/resource_manager/edge_base/vars/leaf.yml",
                           "roles/resource_manager/edge_base/handlers/reload.yml",
                           "roles/resource_manager/edge_dependency/tasks/main.yml"):
                self.assertIn(source, paths)
            payload = root / "roles/resource_manager/edge_base/files/payload.txt"
            payload.write_text("changed\n", encoding="utf-8")
            changed = runtime.qemu._expected_base_image_metadata(
                launch.config, (launch.owner,), names[0], timezone="Etc/UTC",
            )
            self.assertNotEqual(metadata["base_install_fingerprints"],
                                changed["base_install_fingerprints"])
            observed = []
            def capture(play, path, aliases, known, *, check, allow_rescued):
                observed.append((play, json.loads(path.read_bytes())))
                self.assertEqual(aliases, ("vm_1",))
                self.assertEqual(known, launch.config["ssh_known_hosts_file"])
                self.assertFalse(check)
                self.assertTrue(allow_rescued)
                return successful_play()
            installer = pilot_execution._base_installer(
                launch, root, Mock(), pilot_execution._Progress(),
            )
            with (
                patch.object(pilot_execution, "_python_installation", return_value=Mock(
                    ansible_interpreter="/verified/ansible-python",
                )) as bootstrap,
                patch.object(pilot_execution, "AnsibleRunner") as runner,
            ):
                runner.return_value.run_scoped_playbook.side_effect = capture
                for name, ip in zip(names, launch.owner.base_ips):
                    installer(launch.owner, name, ip, launch.config["qemu_base_recipes"][name])
            self.assertEqual(bootstrap.call_count, 2)
            self.assertEqual([play for play, _ in observed], list(recipes["new-owner"].playbooks) * 2)
            for index, tier in enumerate(("cloud", "edge")):
                inventory = observed[index * 2][1]
                self.assertEqual(inventory, observed[index * 2 + 1][1])
                children = inventory["all"]["children"]["base"]["children"]
                self.assertEqual(set(children), {f"base_{tier}"})
                host, = children[f"base_{tier}"]["hosts"].values()
                self.assertEqual(host["ansible_python_interpreter"], "/verified/ansible-python")
                self.assertEqual(inventory["all"]["vars"]["release_channel"], "qualified")
            self.assertIs(prepared.experiment, experiment)

    def test_source_closure_rejects_dynamic_escaping_and_symlink_sources_before_admission(self):
        with _installed_base_fixture() as (root, experiment, _prepared, recipes):
            task = root / "roles/resource_manager/edge_base/tasks/main.yml"
            invalid = (
                "- ansible.builtin.import_tasks: '{{ dynamic }}'\n",
                "- ansible.builtin.include_role: {name: '{{ dynamic }}'}\n",
                "- ansible.builtin.include_vars: {dir: vars}\n",
                "- ansible.builtin.copy: {src: ../../../../outside, dest: /tmp/out}\n",
                "- ansible.builtin.debug: {msg: '{{ lookup(\"file\", \"outside\") }}'}\n",
                "- ansible.builtin.debug: {msg: bad}\n  vars: {ansible_host: localhost}\n",
                "- ansible.builtin.set_fact: {continuum_guest_python_version: bad}\n",
                "- ansible.builtin.debug: {msg: bad}\n  delegate_to: localhost\n",
                "- ansible.builtin.import_tasks: main.yml\n",
                "- ansible.builtin.script: {cmd: '{{ dynamic }}'}\n",
                "- ansible.builtin.set_fact: {'{{ dynamic }}': bad}\n",
            )
            with patch.object(runtime, "admit_hosts") as admit:
                for content in invalid:
                    task.write_text(content, encoding="utf-8")
                    with self.subTest(content=content), self.assertRaises(ValueError):
                        runtime.prepare(experiment, repo_root=root, base_recipes=recipes)
                task.write_text("- ansible.builtin.import_tasks: linked.yml\n", encoding="utf-8")
                task.with_name("linked.yml").symlink_to(task.with_name("configure.yml"))
                with self.assertRaisesRegex(ValueError, "Invalid base role source"):
                    runtime.prepare(experiment, repo_root=root, base_recipes=recipes)
            admit.assert_not_called()

    def test_generic_base_contributions_reject_conflicts_partial_tiers_and_core_overrides(self):
        with _installed_base_fixture() as (_root, experiment, _prepared, recipes):
            selected = experiment.software[0]
            recipe = recipes[selected.id]
            for key in ("ansible_host", "ansible_python_interpreter", "username",
                        "continuum_repo_root", "continuum_resource_manager_type",
                        "continuum_common_base_hosts", "continuum_enable_mahimahi",
                        "inventory_hostname", "groups", "hostvars"):
                forged = runtime.qemu.BaseRecipe(recipe.playbooks, {**recipe.variables, key: "bad"})
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, "reserved"):
                    runtime._select_recipes(experiment, {selected.id: forged})
            for values in ({"registry_ip": False}, {"registry_ip": "host; command"},
                           {"registry_ip": "one", "continuum_registry_ip": "two"}):
                forged = runtime.qemu.BaseRecipe(recipe.playbooks, {**recipe.variables, **values})
                with self.subTest(values=values), self.assertRaisesRegex(ValueError, "registry"):
                    runtime._select_recipes(experiment, {selected.id: forged})
            duplicate = replace(selected, id="second")
            with self.assertRaisesRegex(ValueError, "another contributor"):
                runtime._select_recipes(replace(experiment, software=(selected, duplicate)),
                                        {selected.id: recipe, duplicate.id: recipe})
            cloud, edge = experiment.infrastructure.resources
            worker = replace(cloud, vm_id=3, tags=freeze({}))
            partial = replace(experiment, infrastructure=replace(
                experiment.infrastructure, resources=(cloud, edge, worker),
            ))
            with self.assertRaisesRegex(ValueError, "entire cloud tier"):
                runtime._select_recipes(partial, recipes)

    def test_existing_kubeedge_closure_and_explicit_binary_archive_cache_identity(self):
        root = Path(__file__).resolve().parents[2]
        config = {"base": str(root), "infrastructure": {"wireless_network_preset": ""},
                  "domains": {"software": {"modules": [{
                      "id": "legacy", "type": "kubernetes", "config": {},
                  }]}}}
        qemu = runtime.qemu
        recipe = _recipe(("playbooks/resource_manager/kubeedge_base_install.yml",), {})
        closure = qemu.validate_base_recipe_sources(config, recipe)
        self.assertIn(str(root / "roles/resource_manager/containerd_setup/tasks/runtime_config.yml"),
                      closure)
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "admitted.tar.gz"
            archive.write_bytes(b"first qualified archive")
            experiment = _with_kubernetes(_experiment(Path("/allocation")))
            values = {"continuum_install_binary_override": True,
                      "rm_k8s_binary_override_tarball_path": str(archive)}
            recipe = _recipe(("playbooks/resource_manager/k8s_base_install.yml",), values)
            launch = runtime.plan(experiment, (HostCapacity("local", (1, 2)),),
                                  repo_root=root, username="operator", base_recipes={"k8s": recipe})
            name = launch.owner.base_names[0]
            def metadata():
                return qemu._expected_base_image_metadata(
                    launch.config, (launch.owner,), name, timezone="Etc/UTC",
                )
            before = metadata()
            archive.write_bytes(b"second qualified archive")
            self.assertNotEqual(before["base_install_fingerprints"],
                                metadata()["base_install_fingerprints"])
            inactive = _recipe(recipe.playbooks, {**values, "continuum_install_binary_override": False})
            launch.config["qemu_base_recipes"] = {name: inactive}
            before = metadata()
            archive.unlink()
            self.assertEqual(before, metadata())
            self.assertFalse(any("k8s_binary_override" in item["path"]
                                 for item in before["base_install_fingerprints"]))

    def test_kubecontrol_node_archive_bytes_enter_the_actual_base_fingerprint(self):
        """The admitted role cannot exempt a copied archive from cache identity."""
        qemu = runtime.qemu
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            role = root/'roles/resource_manager/kubecontrol_node'
            (role/'tasks').mkdir(parents=True)
            (role/'defaults').mkdir()
            (role/'defaults/main.yml').write_text('{}\n', encoding='utf-8')
            (role/'tasks/main.yml').write_text(yaml.safe_dump([{
                'name': 'Copy the admitted node archive',
                'ansible.builtin.copy': {
                    'src': '{{ rm_k8s_binary_override_tarball_path }}',
                    'dest': '/tmp/admitted-node.tar.gz', 'mode': '0600',
                },
            }]), encoding='utf-8')
            for name, body in (
                ('modules/software/kubecontrol/base.yml',
                 [{'hosts': 'all', 'roles': ['kubecontrol_node']}]),
                (_COMMON, [{'hosts': 'all', 'tasks': []}]),
            ):
                source = root/name
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text(yaml.safe_dump(body), encoding='utf-8')
            archive = root/'node.tar.gz'
            archive.write_bytes(b'first artifact')
            source_key = 'rm_k8s_binary_override_tarball_path'
            pin_key = 'rm_kubecontrol_node_archive_sha256'
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            recipe = _recipe(('modules/software/kubecontrol/base.yml',), {
                source_key: str(archive), pin_key: digest,
            })
            experiment = _with_kubernetes(_experiment(Path('/allocation')))
            launch = runtime.plan(experiment, (HostCapacity('local', (1, 2)),),
                                  repo_root=root, username='operator', base_recipes={'k8s': recipe})
            name, = launch.owner.base_names

            def metadata():
                return qemu._expected_base_image_metadata(
                    launch.config, (launch.owner,), name, timezone='Etc/UTC',
                )

            before = metadata()
            self.assertIn({'path': 'node.tar.gz', 'sha256': digest},
                          before['base_install_fingerprints'])
            other = root/'other.tar.gz'
            other.write_bytes(b'unrelated file')
            archive.write_bytes(other.read_bytes())
            with self.subTest(fault='replacement'), self.assertRaisesRegex(ValueError, 'pin'):
                metadata()
            new_pin = hashlib.sha256(other.read_bytes()).hexdigest()
            admitted = {source_key: str(archive), pin_key: new_pin}
            launch.config['qemu_base_recipes'] = {name: _recipe(recipe.playbooks, admitted)}
            self.assertNotEqual(before['base_install_fingerprints'],
                                metadata()['base_install_fingerprints'])
            with self.subTest(fault='missing pin'), self.assertRaisesRegex(ValueError, 'pin'):
                qemu.validate_base_recipe_sources(
                    launch.config, _recipe(recipe.playbooks, {source_key: str(archive)}))
            for link in (archive.symlink_to, archive.hardlink_to):
                archive.unlink()
                link(other)
                with self.subTest(link=link), self.assertRaisesRegex(ValueError, 'archive'):
                    metadata()
            archive.unlink()
            archive.write_bytes(other.read_bytes())
            for path in (str(root)+'/./node.tar.gz', '{{ "'+str(archive)+'" }}'):
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'archive'):
                    qemu.validate_base_recipe_sources(
                        launch.config, _recipe(recipe.playbooks, {**admitted, source_key: path}))
            playbook = root/recipe.playbooks[0]
            original = playbook.read_bytes()
            for override in ({source_key: str(other)}, {pin_key: digest}):
                playbook.write_text(yaml.safe_dump([{'hosts': 'all', 'roles': [
                    {'role': 'kubecontrol_node', 'vars': override},
                ]}]))
                with self.subTest(override=override), self.assertRaisesRegex(ValueError, 'archive'):
                    metadata()
            playbook.write_text(yaml.safe_dump([{
                'hosts': 'all', 'vars': {pin_key: digest}, 'roles': ['kubecontrol_node'],
            }]))
            with self.assertRaisesRegex(ValueError, 'artifact inputs'):
                metadata()
            playbook.write_bytes(original)
            archive.unlink()
            with self.assertRaisesRegex(RuntimeError, 'required QEMU base input'):
                metadata()
            launch.config['qemu_base_recipes'] = {name: _recipe(recipe.playbooks, {})}
            with self.assertRaisesRegex(RuntimeError, 'explicit admitted'):
                metadata()

    def test_endpoint_only_request_has_no_cloud_base_or_orchestrator(self):
        fixture = pilot_case(self)
        fixture.ordinary_endpoint("docker.io/library/busybox@sha256:" + "a" * 64)
        experiment = fixture.experiment
        recipes = fixture.recipes()
        with patch.object(runtime, "admit_hosts") as admit:
            selected = runtime.validate_request(experiment, base_recipes=recipes)
        admit.assert_not_called()
        self.assertEqual(set(selected), {"endpoint"})
        launch = runtime.plan(
            experiment, (HostCapacity("local", (3, 11)),), repo_root=Path(__file__).resolve().parents[2],
            username="operator", base_recipes=recipes,
        )
        self.assertEqual(len(launch.guests), 1)
        self.assertEqual(launch.owner.cloud_controller_names + launch.owner.cloud_names, [])
        name, = launch.owner.base_names
        self.assertTrue(name.startswith("base_endpoint_"))
        self.assertEqual(set(launch.config["qemu_base_recipes"]), {name})
        self.assertEqual(launch.config["domains"]["software"]["modules"][0]["type"], "none")
        self.assertEqual(len(launch.addresses), 2)

    def test_public_request_rejection_never_probes_hosts(self):
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        recipe = _recipe(("playbooks/resource_manager/k8s_base_install.yml",), {})
        invalid = replace(experiment, provider=replace(
            experiment.provider, descriptor=replace(DESCRIPTOR, name="unsupported")))
        with patch.object(runtime, "admit_hosts") as admit:
            with self.assertRaisesRegex(ValueError, "QEMU provider"):
                runtime.validate_request(invalid, base_recipes={"k8s": recipe})
            with self.assertRaisesRegex(ValueError, "must use"):
                runtime.validate_request(experiment, base_recipes={
                    "k8s": runtime.qemu.BaseRecipe(("unreviewed.yml",), cache_identity()),
                })
        admit.assert_not_called()

    """Check pure planning and the boundary around host effects."""

    def test_netperf_requires_a_peer_before_deployment(self):
        """A single guest can use emulation, but cannot supply a Netperf pair."""
        experiment = _experiment(Path("/private/single"))
        provider = experiment.provider
        experiment = replace(
            experiment,
            provider=replace(provider, config=freeze({**provider.config, "netperf": True})),
            infrastructure=replace(experiment.infrastructure,
                                   resources=experiment.infrastructure.resources[:1]),
        )
        with self.assertRaisesRegex(ValueError, "at least one planned directed guest link"):
            runtime.plan(experiment, (HostCapacity("local", (3, 11)),),
                         repo_root=Path(__file__).resolve().parents[2], username="operator")

    def test_single_guest_emulation_publishes_empty_network_evidence(self):
        """A configured network with no peers still has an explicit complete receipt."""
        for enabled in (False, True):
            with self.subTest(emulation=enabled), tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                (base / '.continuum').mkdir(mode=0o700)
                experiment = _experiment(base)
                experiment = replace(experiment, infrastructure=replace(
                    experiment.infrastructure,
                    resources=experiment.infrastructure.resources[:1],
                    network=Network(enabled, '4g', freeze({})),
                ))
                launch = runtime.plan(
                    experiment, (HostCapacity('local', (3, 11)),),
                    repo_root=Path(__file__).resolve().parents[2], username='operator',
                )
                self.assertEqual(launch.links, ())
                domains = _bound_fixture(launch)
                with (
                    patch.object(runtime, 'inspect', return_value=frozenset()),
                    patch.object(runtime, 'account_guard'),
                    patch.object(runtime, '_create_workspace'),
                    patch.object(runtime.qemu, 'start'),
                    patch.object(runtime.qemu, 'bind_new_domains', return_value=(domains, ())),
                    patch.object(runtime, '_verify_guest_ssh'),
                    patch.object(runtime.qemu, 'destroy_bound_domains'),
                    patch.object(runtime.qemu, 'scrub_unattached_seeds'),
                    patch.object(launch.owner, 'process') as command,
                ):
                    with runtime.deploy(launch, base_installer=Mock(),
                                        **_deployment_options(launch)) as live:
                        path = base / '.continuum/network_validation.json'
                        if enabled:
                            self.assertEqual(live.network_validation_path, path)
                            report = json.loads(path.read_bytes())
                            self.assertEqual(report['status'], 'complete')
                            self.assertEqual(len(report['allocations']), 1)
                            self.assertEqual(report['bindings'][0]['uuid'], domains[0].uuid)
                            for key in ('links', 'commands', 'probes', 'measurements'):
                                self.assertEqual(report[key], [])
                            self.assertEqual(report['effective_tc_comparison'],
                                             'not_applicable_no_shaped_links')
                        else:
                            self.assertIsNone(live.network_validation_path)
                            self.assertFalse(path.exists())
                    command.assert_not_called()

    def test_network_execution_is_guarded_before_phase_and_failure_rolls_back(self):
        """Network setup receives verified bindings and cannot fail into software execution."""
        for fails in (False, True):
            with self.subTest(fails=fails):
                launch = _phase_launch()
                launch.config["qemu_netperf"] = True
                domains = _bound_fixture(launch)
                evidence = Path("/allocation/.continuum/network_validation.json")
                with (
                    patch.object(runtime, "inspect", return_value=frozenset()),
                    patch.object(runtime, "account_guard"),
                    patch.object(runtime, "_create_workspace"),
                    patch.object(runtime.qemu, "start"),
                    patch.object(runtime.qemu, "bind_new_domains", return_value=(domains, ())),
                    patch.object(runtime, "_verify_guest_ssh") as verify,
                    patch.object(runtime, "apply_directed_links", return_value=evidence,
                                 side_effect=RuntimeError("network failed") if fails else None)
                    as apply,
                    patch.object(runtime.qemu, "destroy_bound_domains") as destroy,
                    patch.object(runtime.qemu, "scrub_unattached_seeds"),
                ):
                    def execute():
                        with runtime.deploy(launch, base_installer=Mock(),
                                            **_deployment_options(launch)) as deployment:
                            self.assertFalse(fails)
                            self.assertEqual(deployment.network_validation_path, evidence)
                    if fails:
                        with self.assertRaisesRegex(RuntimeError, "network failed"):
                            execute()
                    else:
                        execute()
                    verify.assert_called_once_with(launch, wait_for_boot=True)
                    self.assertEqual(apply.call_args.args[1].bindings[0].uuid, domains[0].uuid)
                    destroy.assert_called_once_with(launch.config, launch.owner, domains)

    def test_deploy_keeps_guard_across_phase_and_exact_failure_teardown(self):
        """Use the original verified identities when the phase body fails."""
        launch = _phase_launch()
        qemu = runtime.qemu
        installer = Mock()
        events = []
        domains = _bound_fixture(launch)
        baseline = frozenset({"protected"})

        @contextmanager
        def guard():
            events.append("lock")
            try:
                yield
            finally:
                events.append("unlock")

        def destroy(_config, _owner, bound):
            self.assertEqual(bound, domains)
            events.append("destroy")
            raise RuntimeError("teardown failure")

        with (
            patch.object(runtime, "inspect", return_value=baseline),
            patch.object(runtime, "account_guard", side_effect=guard),
            patch.object(runtime, "_create_workspace"),
            patch.object(qemu, "start", side_effect=lambda *_a, **_k: events.append("start"))
            as start,
            patch.object(qemu, "bind_new_domains", return_value=(domains, ())) as bind,
            patch.object(runtime, "_verify_guest_ssh"),
            patch.object(qemu, "destroy_bound_domains", side_effect=destroy),
            patch.object(qemu, "scrub_unattached_seeds"),
        ):
            with self.assertLogs(level="ERROR"):
                with self.assertRaisesRegex(RuntimeError, "phase failure"):
                    with runtime.deploy(launch, base_installer=installer, **_deployment_options(launch)) as live:
                        events.append("phase")
                        self.assertEqual(live.bindings[0].uuid, domains[0].uuid)
                        self.assertEqual(live.allocations[0].vm_id, 1)
                        self.assertEqual(live.owners[0].workspace, Path("/allocation"))
                        self.assertEqual(live.ssh_key, Path(launch.config["ssh_key"]))
                        self.assertEqual(live.known_hosts, Path(launch.config["ssh_known_hosts_file"]))
                        raise RuntimeError("phase failure")
        self.assertEqual(events, ["lock", "start", "phase", "destroy", "unlock"])
        self.assertEqual(bind.call_count, 2)
        self.assertIs(start.call_args.kwargs["base_installer"], installer)

    def test_changed_binding_during_ssh_never_reaches_phase_or_targets_replacement(self):
        """Rollback stays pinned to the initial identities when a domain changes."""
        launch = _phase_launch()
        domains = _bound_fixture(launch)
        replacement = (replace(domains[0], uuid="replacement"), *domains[1:])
        with (
            patch.object(runtime, "inspect", return_value=frozenset()),
            patch.object(runtime, "account_guard"),
            patch.object(runtime, "_create_workspace"),
            patch.object(runtime.qemu, "start"),
            patch.object(runtime.qemu, "bind_new_domains",
                         side_effect=[(domains, ()), (replacement, ())]),
            patch.object(runtime, "_verify_guest_ssh"),
            patch.object(runtime.qemu, "destroy_bound_domains") as destroy,
            patch.object(runtime.qemu, "scrub_unattached_seeds"),
        ):
            with self.assertRaisesRegex(RuntimeError, "bindings changed during pinned SSH"):
                with runtime.deploy(launch, base_installer=Mock(), **_deployment_options(launch)):
                    self.fail("changed bindings admitted")
        destroy.assert_called_once_with(launch.config, launch.owner, domains)

    def test_deploy_success_retains_or_destroys_exact_domains_as_requested(self):
        """Teardown runs after the phase body and only when configured."""
        for delete in (False, True):
            with self.subTest(delete=delete):
                launch = _phase_launch()
                launch.config["infrastructure"]["delete"] = delete
                domains = _bound_fixture(launch)
                with (
                    patch.object(runtime, "inspect", return_value=frozenset()),
                    patch.object(runtime, "account_guard"),
                    patch.object(runtime, "_create_workspace"),
                    patch.object(runtime.qemu, "start"),
                    patch.object(runtime.qemu, "bind_new_domains", return_value=(domains, ())),
                    patch.object(runtime, "_verify_guest_ssh") as ssh,
                    patch.object(runtime.qemu, "destroy_bound_domains") as destroy,
                    patch.object(runtime.qemu, "scrub_unattached_seeds") as scrub,
                ):
                    with runtime.deploy(launch, base_installer=Mock(), **_deployment_options(launch)):
                        destroy.assert_not_called()
                        scrub.assert_not_called()
                    if delete:
                        destroy.assert_called_once_with(launch.config, launch.owner, domains)
                        scrub.assert_called_once_with(launch.config, launch.owner)
                    else:
                        destroy.assert_not_called()
                        scrub.assert_not_called()
                    self.assertEqual(ssh.call_args_list, [call(launch, wait_for_boot=True)]
                                     + ([] if delete else [call(launch)]))

    def test_retained_producer_rechecks_exact_domains_after_publication(self):
        for drift in ("disappeared", "swapped"):
            with self.subTest(drift=drift):
                launch = _phase_launch()
                launch.config["infrastructure"]["delete"] = False
                domains = _bound_fixture(launch)
                changed = () if drift == "disappeared" else (
                    replace(domains[0], uuid=str(UUID(int=999))), *domains[1:],
                )
                with (
                    patch.object(runtime, "inspect", return_value=frozenset()),
                    patch.object(runtime, "account_guard"),
                    patch.object(runtime, "_create_workspace"),
                    patch.object(runtime.qemu, "start"),
                    patch.object(runtime.qemu, "bind_new_domains", side_effect=[
                        (domains, ()), (domains, ()), (changed, ()),
                    ]),
                    patch.object(runtime, "_verify_guest_ssh"),
                    patch.object(runtime.qemu, "destroy_bound_domains") as destroy,
                    patch.object(runtime.qemu, "scrub_unattached_seeds"),
                ):
                    with self.assertRaisesRegex(RuntimeError, "bindings changed"):
                        with runtime.deploy(
                            launch, base_installer=Mock(), **_deployment_options(launch),
                        ):
                            pass  # Successful publication cannot authorize changed identities.
                destroy.assert_called_once_with(launch.config, launch.owner, domains)

    def test_partial_requested_teardown_scrubs_and_preserves_destroy_failure(self):
        """Secondary scrub failure must not replace the exact teardown error."""
        launch = _phase_launch()
        domains = _bound_fixture(launch)
        with (
            patch.object(runtime, "inspect", return_value=frozenset()),
            patch.object(runtime, "account_guard"),
            patch.object(runtime, "_create_workspace"),
            patch.object(runtime.qemu, "start"),
            patch.object(runtime.qemu, "bind_new_domains", return_value=(domains, ())),
            patch.object(runtime, "_verify_guest_ssh"),
            patch.object(runtime.qemu, "destroy_bound_domains",
                         side_effect=RuntimeError("destroy failed")) as destroy,
            patch.object(runtime.qemu, "scrub_unattached_seeds",
                         side_effect=RuntimeError("scrub failed")) as scrub,
        ):
            with self.assertLogs(level="ERROR") as messages:
                with self.assertRaisesRegex(RuntimeError, "destroy failed"):
                    with runtime.deploy(launch, base_installer=Mock(), **_deployment_options(launch)):
                        pass
        destroy.assert_called_once_with(launch.config, launch.owner, domains)
        scrub.assert_called_once_with(launch.config, launch.owner)
        self.assertIn("scrub failed", " ".join(messages.output))

    def test_deploy_requires_scoped_installer_before_inspecting_host(self):
        """No recipe may fall back to the old inventory-wide installer."""
        launch = _phase_launch()
        with patch.object(runtime, "inspect") as inspect:
            with self.assertRaisesRegex(ValueError, "scoped base installer"):
                with runtime.deploy(launch, **_deployment_options(launch)):
                    self.fail("incomplete recipe admitted")
        inspect.assert_not_called()

    def test_seed_transfer_and_retirement_follow_each_owner(self):
        """Both seed inputs must follow their owner through staging and cleanup."""
        config = {"tmp_dir": "/run/inputs", "infrastructure": {"base_path": "/run/vms"}}
        hosts = [runtime.Machine("operator@" + host, False) for host in ("one", "two")]
        for owner, name in zip(hosts, ("base1", "base2")):
            owner.base_names.append(name)
            owner.copy_to_worker = Mock(return_value=([], []))
            owner.process_on_owner = Mock(return_value=[([], [])])
        runtime.qemu.copy(config, hosts)
        for owner, name in zip(hosts, ("base1", "base2")):
            names = [f"user_data_{name}.yml", f"network_config_{name}.yml"]
            inputs = ["/run/inputs/" + leaf for leaf in [f"domain_{name}.xml", *names]]
            owner.copy_to_worker.assert_called_once_with(config, inputs, "/run/vms/.continuum/")
            with patch.object(runtime.qemu, "_unlink_seed"):
                # Check remote deletion independently of live domain discovery.
                # pylint: disable-next=protected-access
                runtime.qemu._remove_seed_yaml(config, [name], owner)
            self.assertEqual(owner.process_on_owner.call_args_list, [
                call(config, ["rm", "-f", "--", "/run/vms/.continuum/" + leaf],
                     timeout_seconds=30) for leaf in names
            ])

    def test_wrong_hostname_stops_before_boot_wait(self):
        """Never continue with setup on a different guest."""
        owner = Mock()
        owner.process.return_value = [(["unexpected"], [])]
        with self.assertRaisesRegex(RuntimeError, "guest identity"):
            runtime.qemu.verify_pinned_guest(
                {"ssh_pinned_host_keys": True}, owner, "cloud1_usr", "192.0.2.2",
                deadline=runtime.time.monotonic() + 5, wait_for_boot=True,
            )
        owner.process.assert_called_once()

    def test_initial_boot_wait_shares_pinned_hostname_deadline(self):
        """An early SSH response does not imply a finished cloud-init run."""
        owner = Mock()
        config = {"ssh_pinned_host_keys": True}
        status = json.dumps({"status": "done", "extended_status": "done"})
        owner.process.side_effect = [
            [([], ["Connection refused"])], [(["cloud1usr"], [])], [([status], [])],
        ]
        with patch.object(runtime.qemu.time, "monotonic", side_effect=[2, 3, 5, 6]), \
                patch.object(runtime.qemu.time, "sleep"):
            runtime.qemu.verify_pinned_guest(
                config, owner, "cloud1_usr", "192.0.2.2", deadline=12, wait_for_boot=True,
            )
        ssh = "cloud1_usr@192.0.2.2"
        self.assertEqual(owner.process.call_args_list, [
            call(config, ["hostname"], ssh=ssh, timeout_seconds=10),
            call(config, ["hostname"], ssh=ssh, timeout_seconds=7),
            call(config, ["cloud-init", "status", "--wait", "--format", "json"],
                 ssh=ssh, timeout_seconds=6),
        ])

    def test_boot_wait_rejects_bad_status_and_stops_at_deadline(self):
        """Reject failed, missing and degraded status without extending the boot timeout."""
        done = json.dumps({"status": "done", "extended_status": "done"})
        for value, errors, expired in (
            (done, ["Command timed out"], False), ("", [], False), ("invalid", [], False),
            ("[]", [], False), ('{"status":"done"}', [], False),
            ('{"status":"done","extended_status":"degraded done"}', [], False),
            ('{"status":"disabled","extended_status":"disabled"}', [], False),
            (done, [], True),
        ):
            with self.subTest(value=value, expired=expired):
                owner = Mock()
                owner.process.side_effect = [[(["cloud1usr"], [])], [([value], errors)]]
                with patch.object(runtime.qemu.time, "monotonic", side_effect=[0, 5]), \
                        self.assertRaisesRegex(RuntimeError, "cloud-init completion"):
                    runtime.qemu.verify_pinned_guest(
                        {"ssh_pinned_host_keys": True}, owner, "cloud1_usr", "192.0.2.2",
                        deadline=5 if expired else 10, wait_for_boot=True,
                    )
                self.assertEqual(owner.process.call_count, 1 if expired else 2)

    def test_guest_host_key_mismatch_fails_without_retry_or_secret_output(self):
        """A different host key cannot be learned during guest verification."""
        launch = runtime.plan(
            _experiment(Path("/allocation")), (HostCapacity("local", (3, 11)),),
            repo_root=Path(__file__).resolve().parents[2], username="operator",
        )
        guest = launch.guests[0]
        launch.config["ssh_pinned_host_keys"] = True
        with (
            patch.object(launch.owner, "process", return_value=[
                (["untrusted output"], ["REMOTE HOST IDENTIFICATION HAS CHANGED!"]),
            ]) as process,
            patch.object(runtime.qemu.time, "sleep") as sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, "Cannot verify pinned QEMU guest identity"):
                runtime.qemu.verify_pinned_guest(
                    launch.config, launch.owner, guest.name, guest.ip,
                    deadline=runtime.time.monotonic() + 5, wait_for_boot=True,
                )
        process.assert_called_once()
        sleep.assert_not_called()

    def test_stopped_base_seed_retirement_keeps_only_workload_pins(self):
        """A stopped base key is never trusted during workload startup."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "run"
            launch = runtime.plan(_experiment(base), (HostCapacity("local", (3, 11)),),
                                  repo_root=Path(__file__).resolve().parents[2], username="operator")
            owner = launch.owner
            name = owner.base_names[0]
            paths = runtime.qemu._base_image_paths(launch.config, name)
            trust = Path(launch.config["ssh_known_hosts_file"])
            seed = Path(paths["cloud_init"])
            trust.parent.mkdir(parents=True)
            seed.parent.mkdir()
            seed.touch()
            trust.write_text(
                f"{owner.base_ips[0]} ssh-ed25519 temporary\n"
                f"{launch.guests[0].ip} ssh-ed25519 workload\n", encoding="ascii",
            )
            runtime.qemu._retire_base_seeds(launch.config, [(owner, name, name, "missing")])
            self.assertFalse(seed.exists())
            self.assertEqual(trust.read_text(encoding="ascii"),
                             f"{launch.guests[0].ip} ssh-ed25519 workload\n")
            self.assertEqual(trust.stat().st_mode & 0o777, 0o600)

    def test_cached_base_slots_retire_unused_seeds_before_all_or_partial_hits(self):
        """A cached base image is kept, while its unused new seed and trust are retired."""
        for partial_hit in (False, True):
            with self.subTest(partial_hit=partial_hit), tempfile.TemporaryDirectory() as directory:
                base = Path(directory) / "run"
                launch = runtime.plan(
                    _experiment(base), (HostCapacity("local", (3, 11)),),
                    repo_root=Path(__file__).resolve().parents[2], username="operator",
                )
                config, owner = launch.config, launch.owner
                config["ssh_pinned_host_keys"] = True
                cached = owner.base_names[0]
                if partial_hit:
                    owner.base_names.append("base1_operator")
                    owner.base_ips.append("192.168.90.3")
                    config["qemu_base_recipes"] = dict(config["qemu_base_recipes"])
                    config["qemu_base_recipes"]["base1_operator"] = _recipe((), {})
                files, trust = _fixture_seed_files(launch, owner.base_names)
                paths = runtime.qemu._base_image_paths(config, cached)
                Path(paths["image"]).parent.mkdir()
                Path(paths["image"]).touch()
                Path(paths["cloud_init"]).touch()
                runner = Mock()
                runner.run_playbook.side_effect = RuntimeError("prepare boundary")
                entries = (["base1"], [(owner, "base1_operator", "base1", "missing")])
                with (
                    patch.object(runtime.qemu, "_expected_base_image_metadata", return_value={}),
                    patch.object(runtime.qemu, "_select_base_image_rebuilds",
                                 return_value=entries if partial_hit else ([], [])),
                    patch.object(runtime.qemu, "_domain_uuids", return_value=[]),
                ):
                    if partial_hit:
                        with self.assertRaisesRegex(RuntimeError, "prepare boundary"):
                            runtime.qemu.base_image(config, (owner,), runner=runner,
                                                    base_installer=Mock())
                    else:
                        runtime.qemu.base_image(config, (owner,), runner=runner,
                                                base_installer=Mock())
                self.assertFalse(any(path.exists() for path in files[cached]))
                self.assertNotIn(owner.base_ips[0], trust.read_text(encoding="ascii"))
                self.assertTrue(Path(paths["image"]).is_file())
                self.assertTrue(Path(paths["cloud_init"]).is_file())
                if partial_hit:
                    self.assertTrue(all(path.exists() for path in files["base1_operator"]))
                    self.assertIn(owner.base_ips[1], trust.read_text(encoding="ascii"))

    def test_failure_seed_scrub_leaves_seeds_referenced_by_live_domains(self):
        """Only stopped or never launched domains may lose seed artifacts."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "run"
            launch = runtime.plan(_experiment(base), (HostCapacity("local", (3, 11)),),
                                  repo_root=Path(__file__).resolve().parents[2], username="operator")
            live, stopped = launch.guests
            files, trust = _fixture_seed_files(launch, [live.name, stopped.name])
            config, owner = launch.config, launch.owner
            config["ssh_pinned_host_keys"] = True
            seeds = {
                guest.name: Path(runtime.qemu._base_image_paths(config, guest.name)["cloud_init"])
                for guest in launch.guests
            }
            for path in seeds.values():
                path.parent.mkdir(exist_ok=True)
                path.touch()
            with (
                patch.object(runtime.qemu, "_domain_uuids", return_value=["live"]),
                patch.object(runtime.qemu, "_domain_xml",
                             return_value=_domain(live.name, seeds[live.name].parent)),
            ):
                runtime.qemu.scrub_unattached_seeds(config, owner)
                runtime.qemu.scrub_unattached_seeds(config, owner)
            self.assertTrue(seeds[live.name].exists())
            self.assertFalse(seeds[stopped.name].exists())
            self.assertTrue(all(path.exists() for path in files[live.name]))
            self.assertFalse(any(path.exists() for path in files[stopped.name]))
            self.assertIn(live.ip, trust.read_text(encoding="ascii"))
            self.assertNotIn(stopped.ip, trust.read_text(encoding="ascii"))

    def test_base_binding_change_after_ssh_stops_privileged_installer(self):
        """The pinned SSH reply is insufficient when the base UUID changed."""
        qemu = runtime.qemu
        launch = runtime.plan(
            _with_kubernetes(_experiment(Path("/allocation"))),
            (HostCapacity("local", (3, 11)),), repo_root=Path(__file__).resolve().parents[2], username="operator",
            base_recipes={"k8s": _recipe((
                "playbooks/resource_manager/k8s_base_install.yml",
            ), {})},
        )
        config, owner = launch.config, launch.owner
        config["ssh_pinned_host_keys"] = True
        name = owner.base_names[0]
        binding = qemu.BoundDomain("local", "first-uuid", name, ("/first", "/second"))
        changed = replace(binding, uuid="changed-uuid")
        entries = (["base_cloud_kubernetes_np1_mm0"],
                   [(owner, name, "base_cloud_kubernetes_np1_mm0", "missing")])
        installer = Mock(side_effect=RuntimeError("installer unexpectedly reached"))
        with (
            patch.object(qemu, "_expected_base_image_metadata", return_value={}),
            patch.object(qemu, "_select_base_image_rebuilds", return_value=entries),
            patch.object(qemu, "_remove_seed_yaml"),
            patch.object(qemu, "_domain_uuids", return_value=[]),
            patch.object(qemu, "_owner_process",
                         return_value=[(["Domain base created from /domain.xml"], [])]),
            patch.object(qemu, "bind_new_domains",
                         side_effect=[((binding,), ()), ((changed,), ())]),
            patch.object(qemu, "verify_pinned_guest") as verify,
        ):
            with self.assertRaisesRegex(RuntimeError, "base domain bindings changed"):
                qemu.base_image(config, (owner,), runner=Mock(), base_installer=installer)
        verify.assert_called_once()
        self.assertTrue(verify.call_args.kwargs['wait_for_boot'])
        installer.assert_not_called()

    def test_base_playbook_cannot_inherit_permissive_ansible_ssh_policy(self):
        """The base install uses the same strict trust file as direct guest SSH."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "run"
            launch = runtime.plan(_experiment(base), (HostCapacity("local", (3, 11)),),
                                  repo_root=Path(__file__).resolve().parents[2], username="operator")
            config = launch.config
            config["ssh_pinned_host_keys"] = True
            Path(config["tmp_dir"]).mkdir(parents=True)
            ansible = runtime.qemu.ansible
            with patch.dict(os.environ, {
                "ANSIBLE_HOST_KEY_CHECKING": "False",
                "ANSIBLE_SSH_ARGS": "-o StrictHostKeyChecking=no",
            }):
                runner = ansible.AnsibleRunner(config, (launch.owner,))
                environment = runner._env()
                ansible.create_inventory_vm(config, (launch.owner,), placement_backed=True)
            inventory = (Path(config["tmp_dir"]) / "inventory_vms").read_text(encoding="utf-8")
            self.assertEqual(environment["ANSIBLE_HOST_KEY_CHECKING"], "True")
            self.assertIn("ansible_host_key_checking=True", inventory)
            for text in (environment["ANSIBLE_SSH_ARGS"], inventory):
                self.assertIn("StrictHostKeyChecking=yes", text)
                self.assertIn("IdentityAgent=none", text)
                self.assertIn(config["ssh_known_hosts_file"], text)
                self.assertNotIn("StrictHostKeyChecking=no", text)

    def test_empty_addon_recipe_preserves_stock_base_independently_of_module_order(self):
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        kubernetes, = experiment.software
        addon = replace(kubernetes, id="monitoring", descriptor=OBSERVABILITY, config=freeze({}))
        recipe = _recipe(("playbooks/resource_manager/k8s_base_install.yml",), {})
        kwargs = {"repo_root": Path(__file__).resolve().parents[2], "username": "operator"}
        capacities = (HostCapacity("local", (3, 11)),)
        original = runtime.plan(experiment, capacities, base_recipes={"k8s": recipe}, **kwargs)
        for modules in ((kubernetes, addon), (addon, kubernetes)):
            with self.subTest(order=tuple(module.id for module in modules)):
                actual = runtime.plan(
                    replace(experiment, software=modules), capacities,
                    base_recipes={"k8s": recipe, "monitoring": _recipe((), {})}, **kwargs,
                )
                self.assertEqual(actual.config["qemu_base_recipes"],
                                 original.config["qemu_base_recipes"])

    def test_empty_addon_requires_known_typed_assignment_and_only_core_identity(self):
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        kubernetes, = experiment.software
        addon = replace(kubernetes, id="monitoring", descriptor=OBSERVABILITY, config=freeze({}))
        stock = _recipe(("playbooks/resource_manager/k8s_base_install.yml",), {})
        cases = [
            (replace(addon, assigned_vm_ids=ids), _recipe((), {}))
            for ids in ((), (True,), (99,), (1, 1))
        ]
        cases.extend((addon, recipe) for recipe in (
            _recipe((), {"extra": "value"}),
            _recipe((), {"continuum_guest_python_wrapper_mode": True}),
            _recipe(("playbooks/resource_manager/k8s_base_install.yml",), {}),
            runtime.qemu.BaseRecipe((), {}),
        ))
        cases.append((replace(addon, descriptor=replace(OBSERVABILITY, software_role="orchestrator")),
                      _recipe((), {})))
        for selected, recipe in cases:
            with self.subTest(ids=selected.assigned_vm_ids, recipe=recipe):
                with self.assertRaises(ValueError):
                    runtime.plan(
                        replace(experiment, software=(kubernetes, selected)),
                        (HostCapacity("local", (3, 11)),), repo_root=Path(__file__).resolve().parents[2],
                        username="operator", base_recipes={"k8s": stock, "monitoring": recipe},
                    )

    def test_base_recipe_is_complete_and_bound_to_concrete_slot(self):
        """Canonical software cannot inherit a broad or missing legacy recipe."""
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        recipe = _recipe(
            ("playbooks/resource_manager/k8s_base_install.yml",),
            {"continuum_kubeversion": "1.27.0"},
        )
        capacities = (HostCapacity("local", (3, 11)),)
        kwargs = {"repo_root": Path(__file__).resolve().parents[2], "username": "operator"}
        with self.assertRaisesRegex(ValueError, "base recipes"):
            runtime.plan(experiment, capacities, **kwargs)
        with self.assertRaisesRegex(ValueError, "entire cloud tier"):
            runtime.plan(_with_kubernetes(experiment, (1,)), capacities,
                         base_recipes={"k8s": recipe}, **kwargs)
        launch = runtime.plan(experiment, capacities, base_recipes={"k8s": recipe}, **kwargs)
        slots = launch.config["qemu_base_recipes"]
        self.assertEqual(list(slots), ["base_cloud_kubernetes_np1_mm0_0_operator"])
        bound = slots[launch.owner.base_names[0]]
        self.assertEqual(bound.playbooks, recipe.playbooks)
        self.assertEqual(bound.variables["continuum_kubeversion"], "1.27.0")
        self.assertEqual(bound.variables["continuum_resource_manager_type"], "kubernetes")
        self.assertEqual({key: bound.variables[key] for key in cache_identity()}, cache_identity())
        with patch.object(runtime, "inspect") as inspect:
            with self.assertRaisesRegex(ValueError, "scoped base installer"):
                runtime.run(launch, bridge="br0", gateway="192.168.0.1",
                            reserved_ips=launch.addresses, libvirt_uid=999)
        inspect.assert_not_called()

    def test_canonical_base_rejects_malformed_or_nonempty_prefetch_before_admission(self):
        """Bypassing legacy registry logic still requires an empty preload list."""
        owner = Mock(base_names=[])
        for prefetch in (None, {}, ["image"]):
            config = {"qemu_base_recipes": {}, "prefetch_image_requirements": prefetch}
            with (
                self.subTest(prefetch=prefetch),
                patch.object(runtime.qemu.ansible, "admit_physical_python") as admit,
                self.assertRaisesRegex(ValueError, "preloads"),
            ):
                runtime.qemu.start(config, (owner,))
            admit.assert_not_called()

    def test_python_recipe_identity_accepts_only_all_exact_core_pins(self):
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        identity = dict(cache_identity())
        for key, value in identity.items():
            variables = {**identity, key: value + 1 if isinstance(value, int) else "0" * 64}
            recipe = _recipe(
                ("playbooks/resource_manager/k8s_base_install.yml",), variables,
            )
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "Python"):
                runtime._select_recipes(experiment, {"k8s": recipe})

    def test_recipe_rejects_missing_common_or_python_pins(self):
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        stock = "playbooks/resource_manager/k8s_base_install.yml"
        for playbooks in ((stock,), (_COMMON, stock), (stock, _COMMON, _COMMON)):
            with self.subTest(playbooks=playbooks), self.assertRaisesRegex(
                ValueError, "must use|ordered unique tuple",
            ):
                runtime._select_recipes(experiment, {
                    "k8s": runtime.qemu.BaseRecipe(playbooks, cache_identity()),
                })
        for omitted in (None, *cache_identity()):
            pins = {key: value for key, value in cache_identity().items() if key != omitted}
            if omitted is None:
                pins = {}
            with self.subTest(omitted=omitted), self.assertRaisesRegex(ValueError, "Python"):
                runtime._select_recipes(experiment, {
                    "k8s": runtime.qemu.BaseRecipe((stock, _COMMON), pins),
                })

    def test_canonical_base_metadata_hashes_the_same_recipe_passed_to_installer(self):
        """Cache receipt and exact slot callback consume the same reviewed recipe."""
        root = Path(__file__).resolve().parents[2]
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        playbooks = ("playbooks/resource_manager/k8s_base_install.yml", _COMMON)
        recipe = _recipe(playbooks, {"continuum_kubeversion": "1.27.0"})
        launch = runtime.plan(
            experiment, (HostCapacity("local", (3, 11)),), repo_root=root,
            username="operator", base_recipes={"k8s": recipe},
        )
        qemu = runtime.qemu
        owner = launch.owner
        name = owner.base_names[0]
        with patch.object(qemu, "_base_install_playbooks_for_base_names",
                          side_effect=AssertionError("legacy recipe fallback")):
            before = qemu._expected_base_image_metadata(
                launch.config, (owner,), name, timezone="Etc/UTC",
            )
            for key, value in cache_identity().items():
                changed_python = dict(launch.config)
                original = launch.config["qemu_base_recipes"][name]
                changed_python["qemu_base_recipes"] = {
                    name: _recipe(playbooks, {
                        **original.variables,
                        key: value + 1 if isinstance(value, int) else "0" * 64,
                    }),
                }
                after_python = qemu._expected_base_image_metadata(
                    changed_python, (owner,), name, timezone="Etc/UTC",
                )
                with self.subTest(identity_key=key):
                    self.assertNotEqual(before["base_recipe_inputs"],
                                        after_python["base_recipe_inputs"])
            changed = dict(launch.config)
            changed["qemu_base_recipes"] = {
                name: _recipe(playbooks, {"continuum_kubeversion": "1.27.1"}),
            }
            after = qemu._expected_base_image_metadata(changed, (owner,), name, timezone="Etc/UTC")
        self.assertEqual(before["base_install_playbooks"], list(playbooks))
        self.assertNotEqual(before["base_recipe_inputs"], after["base_recipe_inputs"])
        self.assertIn({"path": playbooks[0], "sha256": qemu._file_digest(root / playbooks[0])},
                      before["base_install_fingerprints"])
        with patch.object(qemu, "_select_base_image_rebuilds") as select:
            with self.assertRaisesRegex(ValueError, "scoped base installer"):
                qemu.base_image(launch.config, (owner,))
        select.assert_not_called()
        calls = []
        qemu._install_canonical_base_recipes(
            launch.config, [(owner, name, "base_cloud_kubernetes_np1_mm0", "missing")],
            lambda *args: calls.append(args),
        )
        self.assertEqual(calls, [
            (owner, name, owner.base_ips[0], launch.config["qemu_base_recipes"][name]),
        ])

    def test_reviewed_base_cache_identity_ignores_only_the_controller_checkout(self):
        """Old checkout paths cannot excuse a missing or obsolete seal policy."""
        source = Path(__file__).resolve().parents[2]
        qemu = runtime.qemu
        name = 'base0_operator'
        owner = runtime.Machine('local', True)
        for version, release in (('none', '20.04'), ('none', '22.04'),
                                 ('v1.27.0', '22.04'), ('v1.35.0', '22.04')):
            with (
                self.subTest(version=version, release=release),
                tempfile.TemporaryDirectory() as directory,
            ):
                orchestrator = 'none' if version == 'none' else 'kubernetes'
                config = {'base': str(source), 'username': 'operator', 'ssh_pinned_host_keys': True,
                          'infrastructure': {'guest_release': release, 'base_path': '/allocation'},
                          'domains': {'software': {'modules': [
                              {'id': orchestrator, 'type': orchestrator, 'config': {}}]}}}
                if version == 'none':
                    recipe = runtime._common_recipe(release)
                else:
                    selection = SimpleNamespace(config={'kube_version': version, 'image_pins': {
                        'pause': {'source_ref': 'registry.k8s.io/pause@sha256:'+'1'*64}}})
                    recipe = kubernetes_base_recipe(selection, '127.0.0.1:5000')

                def expected(root, selected=recipe):
                    current = {**config, 'base': str(root)}
                    current['qemu_base_recipes'] = {name: runtime._bind_recipe(
                        current, name, selected)}
                    metadata = qemu._expected_base_image_metadata(
                        current, (owner,), name, timezone='Etc/UTC')
                    return current, metadata

                original, ready = expected(source)
                inputs = ready['base_recipe_inputs']
                variables = inputs['canonical_variables']
                self.assertEqual(variables['continuum_repo_root'], '.')
                self.assertEqual(original['qemu_base_recipes'][name].variables['continuum_repo_root'],
                                 str(source))
                target = Path(directory)
                for row in ready['base_install_fingerprints']:
                    path = target / row['path']
                    path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source / row['path'], path)
                relocated, equivalent = expected(target)
                self.assertEqual(equivalent, ready)

                old = {**ready, 'base_recipe_inputs': {**inputs, 'canonical_variables': {
                    **variables, 'continuum_repo_root': str(source)}}}
                def reason(current, marker, expected):
                    response = {'status': 'ok', 'metadata_b64': base64.b64encode(
                        json.dumps(marker).encode()).decode()}
                    with patch.object(qemu, '_host_cache_operation', return_value=response):
                        return qemu._base_image_cache_invalid_reason(
                            current, (owner,), name, owner, expected=expected)

                self.assertEqual(inputs['pinned_guest_seed_policy'], 3)
                self.assertEqual(reason(relocated, old, equivalent),
                                 'metadata base_recipe_inputs mismatch')
                for marker in (old, ready):
                    self.assertIsNone(reason(original, marker, ready))
                    stale = {**marker, 'base_recipe_inputs': dict(marker['base_recipe_inputs'])}
                    stale['base_recipe_inputs']['pinned_guest_seed_policy'] = 2
                    self.assertEqual(reason(original, stale, ready),
                                     'metadata base_recipe_inputs mismatch')
                    del stale['base_recipe_inputs']['pinned_guest_seed_policy']
                    self.assertEqual(reason(original, stale, ready),
                                     'metadata base_recipe_inputs mismatch')

                dynamic = qemu.BaseRecipe(recipe.playbooks, {
                    **recipe.variables, 'marker': '{{ continuum_repo_root }}'})
                _, dynamic_metadata = expected(target, dynamic)
                self.assertEqual(dynamic_metadata['base_recipe_inputs']['canonical_variables'][
                    'continuum_repo_root'], str(target))
                with (target / _COMMON).open('a', encoding='utf-8') as stream:
                    stream.write('\n# changed recipe source\n')
                _, changed = expected(target)
                self.assertEqual(changed['base_recipe_inputs']['canonical_variables'][
                    'continuum_repo_root'], str(target))
    def test_endpoint_base_does_not_inherit_cloud_recipe(self):
        """Distinct slots retain the reviewed recipe for their own assigned guests."""
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        endpoint = Resource(3, "client", "endpoint", 0, VmSpec(1, 1.0, 1.0, 0.0, 0.0), freeze({}))
        experiment = replace(
            experiment,
            infrastructure=replace(
                experiment.infrastructure, resources=(*experiment.infrastructure.resources, endpoint),
            ),
            software=(*experiment.software, ModuleSelection(
                "endpoint", ENDPOINT, Selector("endpoint", ()), (3,), freeze({}), freeze({}),
            )),
        )
        cloud = "playbooks/resource_manager/k8s_base_install.yml"
        edge_client = "playbooks/resource_manager/endpoint_base_install.yml"
        recipes = {
            "k8s": _recipe((cloud,), {}),
            "endpoint": _recipe((edge_client,), {}),
        }
        for username in ("operator", "op_base_cloud", "op_base_edge"):
            with self.subTest(username=username):
                launch = runtime.plan(
                    experiment, (HostCapacity("local", (3, 11)),),
                    repo_root=Path(__file__).resolve().parents[2], username=username,
                    base_recipes=recipes,
                )
                actual = launch.config["qemu_base_recipes"]
                self.assertEqual(
                    {name: recipe.playbooks for name, recipe in actual.items()},
                    {
                        f"base_cloud_kubernetes_np1_mm0_0_{username}": (cloud, _COMMON),
                        f"base_endpoint_np1_mm0_0_{username}": (edge_client, _COMMON),
                    },
                )

    def test_explicit_binary_override_requires_its_source_before_admission(self):
        """An explicit override is module intent; a username cannot activate it."""
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        recipe = _recipe(
            ("playbooks/resource_manager/k8s_base_install.yml",),
            {"continuum_install_binary_override": True},
        )
        with patch.object(runtime, "admit_hosts") as admit:
            with self.assertRaisesRegex(RuntimeError, "rm_k8s_binary_override_tarball_path"):
                runtime.prepare(experiment, repo_root=Path(__file__).resolve().parents[2],
                                base_recipes={"k8s": recipe})
        admit.assert_not_called()
        runtime.plan(
            experiment, (HostCapacity("local", (3, 11)),),
            repo_root=Path(__file__).resolve().parents[2], username="operator_kubecontrol",
            base_recipes={"k8s": _recipe(recipe.playbooks, {})},
        )

    def test_failed_base_seal_cannot_publish_a_ready_marker(self):
        """The pinned base must drop its static address before any clone can start."""
        qemu = runtime.qemu
        with tempfile.TemporaryDirectory() as directory:
            launch = runtime.plan(
                _experiment(Path(directory)), (HostCapacity("local", (3, 11)),),
                repo_root=Path(__file__).resolve().parents[2], username="operator",
            )
            owner, config = launch.owner, launch.config
            config["ssh_pinned_host_keys"] = True
            name = owner.base_names[0]
            binding = qemu.BoundDomain("local", "base-uuid", name, ("disk", "seed"))
            slot = qemu.orchestration_schema.normalized_base_name(name)
            errors = ["rm: cannot remove /etc/netplan/50-cloud-init.yaml: Permission denied"]
            with (
                patch.object(qemu, "_select_base_image_rebuilds",
                             return_value=([slot], [(owner, name, slot, "missing")])),
                patch.object(qemu, "_domain_uuids", return_value=[]),
                patch.object(qemu, "_owner_process",
                             return_value=[(["Domain base created from /domain.xml"], [])]),
                patch.object(qemu, "bind_new_domains", return_value=([binding], [])),
                patch.object(qemu, "_inspect_local_domain", return_value=binding),
                patch.object(qemu, "verify_pinned_guest"),
                patch.object(owner, "process", side_effect=[[([], [])], [([], errors)]]) as process,
                patch.object(qemu, "_write_base_image_metadata") as write,
            ):
                with self.assertRaisesRegex(RuntimeError, "Cannot seal"):
                    qemu.base_image(config, (owner,), runner=Mock(), base_installer=Mock())
            write.assert_not_called()
            command = process.call_args.args[1]
            self.assertEqual(command[:4], ["sudo", "-n", "sh", "-c"])
            seal, = shlex.split(command[4])
            netplan = [shlex.split(line) for line in seal.splitlines() if "netplan" in line]
            self.assertEqual(netplan, [["rm", "-f", "--", "/etc/netplan/50-cloud-init.yaml"]])
            self.assertNotIn("/etc/cloud/cloud.cfg.d", seal)

    def test_changed_installer_inputs_prevent_canonical_ready_publication(self):
        """An installer change cannot produce a ready marker for different bytes."""
        qemu = runtime.qemu
        recipe = _recipe(("playbooks/resource_manager/k8s_base_install.yml",), {})
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        launch = runtime.plan(
            experiment, (HostCapacity("local", (3, 11)),), repo_root=Path(__file__).resolve().parents[2],
            username="operator", base_recipes={"k8s": recipe},
        )
        owner = launch.owner
        name = owner.base_names[0]
        normalized = "base_cloud_kubernetes_np1_mm0"
        current = {"base_install_fingerprints": [{"sha256": "before"}]}

        def install(*_args):
            current["base_install_fingerprints"] = [{"sha256": "after"}]

        with (
            patch.object(qemu, "_expected_base_image_metadata",
                         side_effect=lambda *_args, **_kwargs: dict(current)),
            patch.object(qemu, "_select_base_image_rebuilds",
                         return_value=([normalized], [(owner, name, normalized, "missing")])),
            patch.object(qemu, "_owner_process",
                         side_effect=[[(["Domain base created from /domain.xml"], [])],
                                      [([], [])]]),
            patch("infrastructure.infrastructure.add_ssh"),
            patch.object(qemu, "_wait_for_cloud_init"),
            patch.object(owner, "process", return_value=[([], [])]),
            patch.object(qemu, "_confirm_base_vms_stopped"),
            patch.object(qemu, "_write_base_image_metadata") as write,
        ):
            with self.assertRaisesRegex(RuntimeError, "base recipe changed.*" + name):
                qemu.base_image(launch.config, (owner,), runner=Mock(), base_installer=install)
        write.assert_not_called()

    def test_plan_passes_exact_specs_without_creating_workspace(self):
        """Carry identities and resources without projecting tier sizing."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "run"
            experiment = _experiment(base)
            plan = runtime.plan(experiment, (HostCapacity("local", (3, 11)),),
                                  repo_root=Path(__file__).resolve().parents[2], username="operator")
            self.assertFalse(base.exists())
        self.assertEqual(tuple(guest.placement.resource for guest in plan.guests),
                         experiment.infrastructure.resources)
        self.assertEqual(plan.addresses, frozenset({"192.168.100.2", "192.168.100.3",
                                                   "192.168.90.2"}))
        self.assertNotIn("cloud_cores", plan.config["infrastructure"])

    def test_global_common_targets_only_residual_rebuilt_raw_bases(self):
        qemu = runtime.qemu
        modern = "base_cloud_kubernetes_operator"
        empty = "base_endpoint_operator"
        legacy = "base_edge_kubeedge_operator"
        cached = "base_cloud_cached_operator"
        owner = Mock(is_local=True, base_names=[modern, empty, legacy, cached],
                     base_ips=["192.168.90.2", "192.168.90.3", "192.168.90.4", "192.168.90.5"])
        entries = [(owner, name, name, "missing") for name in (modern, empty, legacy)]
        for recipes, expected in (
            ({modern: qemu.BaseRecipe(("stock.yml", _COMMON), {}),
              empty: qemu.BaseRecipe((), {}), legacy: qemu.BaseRecipe(("stock.yml",), {})},
             [empty, legacy]),
            ({name: qemu.BaseRecipe(("stock.yml", _COMMON), {})
              for name in owner.base_names}, []),
            (None, [modern, empty, legacy]),
        ):
            config = {"infrastructure": {"base_path": "/allocation"},
                      "ssh_pinned_host_keys": True, "prefetch_image_requirements": []}
            if recipes is not None:
                config["qemu_base_recipes"] = recipes
            runner = Mock()
            with (
                self.subTest(recipes=recipes),
                patch.object(qemu, "validate_canonical_base_install"),
                patch.object(qemu, "_controller_timezone", return_value="Etc/UTC"),
                patch.object(qemu, "_expected_base_image_metadata", return_value={}),
                patch.object(qemu, "_select_base_image_rebuilds", return_value=(
                    [name for _, name, _, _ in entries], entries,
                )),
                patch.object(qemu, "_remove_seed_yaml"),
                patch.object(qemu, "_retire_seed_trust"),
                patch.object(qemu, "_domain_uuids", return_value=[]),
                patch.object(qemu.orchestration_schema, "base_images_by_host", return_value={}),
                patch.object(qemu, "_owner_process", return_value=[(
                    ["Domain base created from /domain.xml"], [],
                )]),
                patch.object(qemu, "bind_new_domains") as bind,
                patch.object(qemu, "verify_pinned_guest"),
                patch.object(qemu, "_verify_canonical_base_snapshot"),
                patch.object(qemu, "_install_canonical_base_recipes"),
                patch.object(qemu, "_base_install_playbooks_for_base_names", return_value=[]),
                patch.object(qemu, "_verify_base_bindings") as verify,
                patch.object(qemu, "_mahimahi_enabled", return_value=False),
                patch("infrastructure.image_registry.has_prefetch_requirements",
                      return_value=False) as prefetch,
                patch.object(owner, "process", side_effect=RuntimeError("stop after common")),
            ):
                domains = tuple(qemu.BoundDomain("local", f"uuid-{index}", name, ())
                                for index, name in enumerate((modern, empty, legacy)))
                bind.return_value = (domains, ())
                with self.assertRaisesRegex(RuntimeError, "stop after common"):
                    qemu.base_image(config, (owner,), runner=runner, base_installer=Mock())
                verify.assert_called_once_with(config, owner, set(), domains)
                self.assertEqual(prefetch.call_count, int(recipes is None))
            calls = [item for item in runner.run_playbook.call_args_list
                     if item.args[0] == _COMMON]
            self.assertEqual(len(calls), bool(expected))
            if expected:
                self.assertEqual(calls[0].kwargs["extra_vars"], {
                    "continuum_common_base_hosts": ":".join(expected),
                    "continuum_enable_mahimahi": False,
                })

    def test_unqualified_requests_fail_before_host_admission(self):
        """Unsupported phase/module/provider requests fail before host effects."""
        experiment = _experiment(Path("/allocation"))
        variants = (
            replace(experiment, software=(
                ModuleSelection("k8s", KUBERNETES, Selector("cloud", ()), (1,), freeze({}),
                                freeze({})),
            )),
            replace(experiment, benchmark=ModuleSelection(
                "vision", BENCHMARK, Selector("cloud", ()), (1,), freeze({}), freeze({}),
            )),
            replace(experiment, run=replace(experiment.run, prepare_for_resume=True)),
            replace(experiment, run=replace(experiment.run,
                                            targets=("infrastructure", "software"))),
            replace(experiment, provider=replace(
                experiment.provider, descriptor=replace(DESCRIPTOR, name="unsupported")
            )),
        )
        with patch.object(runtime, "admit_hosts") as admit:
            for variant in variants:
                with self.subTest(variant=variant), self.assertRaisesRegex(ValueError, "pilot"):
                    runtime.prepare(variant, repo_root=Path(__file__).resolve().parents[2])
        admit.assert_not_called()

    def test_workspace_rejects_unsafe_ancestors(self):
        """A writable non-sticky ancestor can replace the checked run root."""
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            base = parent / "run"
            parent.chmod(0o777)
            base.mkdir(mode=0o755)
            launch = runtime.plan(_experiment(base), (HostCapacity("local", (3, 11)),),
                                  repo_root=Path(__file__).resolve().parents[2], username="operator")
            with patch.object(runtime.pwd, "getpwuid") as account:
                account.return_value.pw_name = "operator"
                account.return_value.pw_dir = str(parent)
                with self.assertRaisesRegex(RuntimeError, "untrusted.*ancestor"):
                    runtime._inspect_workspace(launch, os.geteuid() + 1)

    def test_workspace_checks_the_actual_service_on_a_private_parent(self):
        """A supplied UID and matching ACL must also name the local QEMU service."""
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            base = parent / "run"
            base.mkdir()
            base.chmod(0o711)
            launch = runtime.plan(_experiment(base), (HostCapacity("local", (3, 11)),),
                                  repo_root=Path(__file__).resolve().parents[2],
                                  username=pwd.getpwuid(os.geteuid()).pw_name)
            uid = os.geteuid() + 1
            with patch.object(pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=uid)), \
                    patch.object(runtime.host_workspace, "_acl") as read:
                parent.chmod(0o711)
                runtime._inspect_workspace(launch, uid)
                read.assert_not_called()
                parent.chmod(0o710)
                acl = ("user::rwx", f"user:{uid}:--x", "group::---", "mask::--x", "other::---")
                read.return_value = acl
                runtime._inspect_workspace(launch, uid)
                read.assert_called_once_with(parent)
                read.return_value = (acl[0], f"user:{uid + 1}:--x", *acl[2:])
                for supplied in (uid, uid + 1):
                    with self.subTest(supplied=supplied), self.assertRaisesRegex(
                        RuntimeError, "traversal"
                    ):
                        runtime._inspect_workspace(launch, supplied)

    def test_workspace_grants_traversal_only_to_configured_libvirt_uid(self):
        """Scope the ACL to the newly created private workspace."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            launch = runtime.plan(_experiment(base), (HostCapacity("local", (3, 11)),),
                                  repo_root=Path(__file__).resolve().parents[2], username="operator")
            qemu_uid = os.geteuid() + 1
            with patch.object(runtime.host_workspace.subprocess, "run") as command:
                runtime._create_workspace(launch, qemu_uid)
            workspace = base / ".continuum"
            self.assertEqual(workspace.stat().st_mode & 0o777, 0o700)
            self.assertTrue((workspace / "images").is_dir())
            self.assertEqual(command.call_args_list, [
                call(["setfacl", "-k", "--", str(workspace)], check=True, timeout=10),
                call(["setfacl", "--set",
                      f"user::rwx,user:{qemu_uid}:--x,group::---,mask::--x,other::---",
                      "--", str(workspace)], check=True, timeout=10),
            ])

    def test_guard_has_one_stable_inode_and_rejects_contention(self):
        """A second invocation under the account cannot use a different root."""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with runtime.account_guard(home):
                path = home / ".continuum-qemu-account.lock"
                inode = path.stat().st_ino
                with self.assertRaisesRegex(RuntimeError, "account.*active"):
                    with runtime.account_guard(home):
                        self.fail("second lock admitted")
            with runtime.account_guard(home):
                self.assertEqual(path.stat().st_ino, inode)

    def test_run_rechecks_inventory_under_guard_before_workspace_effects(self):
        """A new protected domain invalidates the read-only admission."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "run"
            plan = runtime.plan(_experiment(base), (HostCapacity("local", (3, 11)),),
                                  repo_root=Path(__file__).resolve().parents[2], username="operator")
            installer = Mock()
            with (
                patch.object(runtime, "account_guard") as guard,
                patch.object(runtime, "inspect", side_effect=[{"first"}, {"changed"}]) as inspect,
                patch.object(runtime.qemu, "start") as start,
            ):
                with self.assertRaisesRegex(RuntimeError, "inventory changed"):
                    runtime.run(plan, bridge="br0", gateway="192.168.0.1",
                                reserved_ips=plan.addresses, libvirt_uid=999,
                                base_installer=installer)
                self.assertEqual(inspect.call_count, 2)
                guard.assert_called_once()
                start.assert_not_called()
                self.assertFalse(base.exists())

    def test_shared_network_check_rejects_a_collision_for_another_owners_guest(self):
        launch = runtime.plan(_experiment(Path('/allocation')),
                              (HostCapacity('local', (3, 11)),),
                              repo_root=Path(__file__).resolve().parents[2], username='operator')
        remote_guest = '192.168.100.200'
        observations = (
            [{'linkinfo': {'info_kind': 'bridge'}, 'flags': ['UP']}],
            [{'ifname': 'br0', 'addr_info': [{'local': '192.168.0.1', 'prefixlen': 16}]}],
            [{'dst': remote_guest, 'lladdr': '00:11:22:33:44:55'}],
        )
        with patch.object(runtime, '_ip_json', side_effect=observations):
            with self.assertRaisesRegex(RuntimeError, 'existing link-layer neighbor'):
                runtime._inspect_network(launch, 'br0', '192.168.0.1', launch.addresses,
                                         all_addresses=launch.addresses | {remote_guest})

    def test_preflight_rejects_occupied_address_and_wrong_gateway(self):
        """Read-only admission checks both the neighbor table and the bridge route."""
        launch = runtime.plan(
            _experiment(Path("/allocation")), (HostCapacity("local", (3, 11)),),
            repo_root=Path(__file__).resolve().parents[2], username="operator",
        )
        network = (
            [{"linkinfo": {"info_kind": "bridge"}, "flags": ["UP"]}],
            [{"ifname": "br0", "addr_info": [{"local": "192.168.0.1", "prefixlen": 16}]}],
        )
        occupied = [{"dst": "192.168.90.2", "lladdr": "00:11:22:33:44:55"}]
        with patch.object(runtime, "_inspect_workspace"):
            with patch.object(launch.owner, "process_on_owner", side_effect=[
                [([json.dumps(result)], [])] for result in (*network, occupied)
            ]):
                with self.assertRaisesRegex(RuntimeError, "existing link-layer neighbor"):
                    runtime.inspect(launch, bridge="br0", gateway="192.168.0.1",
                                    reserved_ips=launch.addresses, libvirt_uid=999)

            with patch.object(launch.owner, "process_on_owner", side_effect=[
                [([json.dumps(result)], [])] for result in (*network, [])
            ]):
                with self.assertRaisesRegex(RuntimeError, "cannot verify.*gateway"):
                    runtime.inspect(launch, bridge="br0", gateway="192.168.0.99",
                                    reserved_ips=launch.addresses, libvirt_uid=999)

    def test_partial_launch_rolls_back_bound_domain_only(self):
        """Use observed UUID and exact disks after a failed create."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "run"
            launch = runtime.plan(_experiment(base), (HostCapacity("local", (3, 11)),),
                                  repo_root=Path(__file__).resolve().parents[2], username="operator")
            installer = Mock()
            image_path = base / ".continuum" / "images"
            baseline = frozenset({"protected-uuid"})
            good = launch.guests[0].name
            protected = launch.guests[1].name
            identities = ("protected-uuid", "new-uuid", "conflict-uuid")
            docs = {
                "new-uuid": _domain(good, image_path),
                "conflict-uuid": _domain(protected, Path("/other-allocation")),
            }
            with (
                patch.object(runtime, "inspect", return_value=baseline),
                patch.object(runtime, "account_guard"),
                patch.object(runtime, "_create_workspace",
                             side_effect=lambda *_: image_path.mkdir(parents=True)),
                patch.object(runtime.qemu, "start", side_effect=RuntimeError("create failed"))
                as start,
                patch.object(runtime.qemu, "_domain_xml",
                             side_effect=lambda _config, _owner, uuid: docs[uuid]),
                patch.object(runtime.qemu, "_domain_uuids", side_effect=[
                    identities, identities, identities, identities,
                    ("protected-uuid", "conflict-uuid"),
                ]),
                patch.object(runtime.qemu, "scrub_unattached_seeds") as scrub,
                patch.object(runtime.qemu, "_system_virsh") as virsh,
            ):
                with self.assertLogs(level="ERROR") as messages:
                    with self.assertRaisesRegex(RuntimeError, "create failed"):
                        runtime.run(launch, bridge="br0", gateway="192.168.0.1",
                                    reserved_ips=launch.addresses, libvirt_uid=999,
                                    base_installer=installer)
            self.assertEqual(start.call_args.kwargs, {
                "guests": launch.guests,
                "bridge_gateway": ("br0", "192.168.0.1"),
                "fresh_workspace": True,
                "base_installer": installer,
            })
            virsh.assert_called_once_with(launch.config, launch.owner, "destroy", "new-uuid")
            scrub.assert_called_once_with(launch.config, launch.owner)
            self.assertIn("conflict-uuid", " ".join(messages.output))
            self.assertTrue(image_path.is_dir())


def _domain(name, image_path):
    return ElementTree.fromstring(
        f"<domain><name>{name}</name><devices>"
        f"<disk type='file'><target dev='vda'/><source file='{image_path}/{name}.qcow2'/></disk>"
        f"<disk type='file'><target dev='vdb'/><source file='{image_path}/user_data_{name}.img'/>"
        "</disk></devices></domain>"
    )


def _fixture_seed_files(launch, names):
    config, owner = launch.config, launch.owner
    trust = Path(config["ssh_known_hosts_file"])
    trust.parent.mkdir(parents=True)
    temporary = Path(config["tmp_dir"])
    temporary.mkdir()
    files = {}
    for name in names:
        copies = tuple(path / f"{kind}_{name}.yml" for path in (temporary, temporary.parent)
                       for kind in ("user_data", "network_config"))
        for path in copies:
            path.touch()
        files[name] = copies
    addresses = (*owner.base_ips, *(guest.ip for guest in launch.guests))
    trust.write_text("".join(f"{ip} ssh-ed25519 fixture\n" for ip in addresses), encoding="ascii")
    return files, trust


@contextmanager
def _installed_base_fixture():
    """Install a descriptor/runtime and literal source closure outside the core catalog."""
    from modules.pilot_execution import _base_recipes
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = root / "modules/software/edge_stack"
        package.mkdir(parents=True)
        (package / "descriptor.py").write_text(
            "from input.configuration.descriptor_discovery import ModuleDescriptor, ModuleKind\n"
            "from resource_manager.owned_plan import PlaybookAction\n"
            "def resolve(options, path, key):\n"
            "    if options != {'release_channel': 'qualified'}: raise ValueError('channel')\n"
            "    return dict(options)\n"
            "def actions(selection, resources):\n"
            "    return (PlaybookAction('playbooks/edge_base.yml', selection.assigned_vm_ids),)\n"
            "DESCRIPTOR = ModuleDescriptor(ModuleKind.SOFTWARE, 'edge_stack', "
            "software_role='orchestrator', resolve_options=resolve, plan_actions=actions)\n",
            encoding="utf-8",
        )
        (package / "runtime.py").write_text(
            "from modules.runtime_dispatch import SoftwareRuntime\n"
            "from infrastructure.qemu.qemu import BaseRecipe\n"
            "def preflight(experiment, plan, selection, actions):\n"
            "    if dict(selection.config) != {'release_channel': 'qualified'}: "
            "raise ValueError('module option')\n"
            "    if len(actions) != 1: raise ValueError('module actions')\n"
            "def recipe(selection, authority):\n"
            "    return BaseRecipe(('playbooks/edge_base.yml', "
            "'playbooks/infrastructure/common_base_install.yml'), dict(selection.config))\n"
            "RUNTIME = SoftwareRuntime('edge_stack', preflight, recipe, lambda context: None)\n",
            encoding="utf-8",
        )
        source = Path(__file__).resolve().parents[2]
        common = root / _COMMON
        common.parent.mkdir(parents=True)
        shutil.copyfile(source / _COMMON, common)
        shutil.copytree(source / "roles/infrastructure/netperf", root / "roles/infrastructure/netperf")
        sources = {
            "playbooks/edge_base.yml": "- import_playbook: edge_play.yml\n",
            "playbooks/edge_play.yml":
                "- hosts: base_cloud:base_edge\n  vars_files: [edge_vars.yml]\n  roles: [edge_base]\n",
            "playbooks/edge_vars.yml": "module_extra: fixed\n",
            "roles/resource_manager/edge_base/tasks/main.yml":
                "- ansible.builtin.import_tasks: configure.yml\n",
            "roles/resource_manager/edge_base/tasks/configure.yml":
                "- ansible.builtin.include_vars: leaf.yml\n"
                "- ansible.builtin.copy: {src: payload.txt, dest: /tmp/payload}\n",
            "roles/resource_manager/edge_base/vars/leaf.yml": "module_leaf: fixed\n",
            "roles/resource_manager/edge_base/handlers/main.yml":
                "- ansible.builtin.import_tasks: reload.yml\n",
            "roles/resource_manager/edge_base/handlers/reload.yml":
                "- ansible.builtin.debug: {msg: reloaded}\n",
            "roles/resource_manager/edge_base/meta/main.yml": "dependencies: [edge_dependency]\n",
            "roles/resource_manager/edge_base/files/payload.txt": "fixture\n",
            "roles/resource_manager/edge_dependency/tasks/main.yml":
                "- ansible.builtin.debug: {msg: qualified}\n",
        }
        for relative, content in sources.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        descriptor = discover_modules(root / "modules")[(ModuleKind.SOFTWARE, "edge_stack")]
        experiment = _experiment(root / "allocation")
        cloud, edge = experiment.infrastructure.resources
        edge = replace(edge, tier="edge")
        selection = ModuleSelection(
            "new-owner", descriptor,
            Selector("new-scope", (freeze({"tier": "cloud"}), freeze({"tier": "edge"}))), (1, 2),
            freeze(descriptor.resolve_options({"release_channel": "qualified"}, "fixture", "config")),
            freeze({}),
        )
        experiment = replace(
            experiment, run=replace(experiment.run, targets=("infrastructure", "software")),
            infrastructure=replace(experiment.infrastructure, resources=(cloud, edge)),
            software=(selection,),
            sources=tuple(SourceIdentity(root / f"source-{index}.yaml", "a" * 64)
                          for index in range(3)),
        )
        prepared = prepare_lock(experiment)
        recipes = _base_recipes(experiment, prepared, repo_root=root)
        yield root, experiment, prepared, recipes


def _with_kubernetes(experiment, vm_ids=(1, 2)):
    return replace(
        experiment,
        run=replace(experiment.run, targets=("infrastructure", "software")),
        software=(ModuleSelection(
            "k8s", KUBERNETES, Selector("cloud", ()), vm_ids,
            freeze({"kube_version": "v1.27.0"}), freeze({}),
        ),),
    )


def _phase_launch():
    return runtime.plan(
        _with_kubernetes(_experiment(Path("/allocation"))),
        (HostCapacity("local", (3, 11)),), repo_root=Path(__file__).resolve().parents[2], username="operator",
        base_recipes={
            "k8s": _recipe(("playbooks/resource_manager/k8s_base_install.yml",), {}),
        },
    )


def _bound_fixture(launch):
    return tuple(
        runtime.qemu.BoundDomain(
            "local", f"verified-{index}", guest.name,
            (f"/allocation/.continuum/images/{guest.name}.qcow2",
             f"/allocation/.continuum/images/user_data_{guest.name}.img"),
        )
        for index, guest in enumerate(launch.guests, start=1)
    )


def _deployment_options(launch):
    return {
        "bridge": "br0", "gateway": "192.168.0.1", "reserved_ips": launch.addresses,
        "libvirt_uid": 999,
    }


class RetainedPhaseCase(unittest.TestCase):
    """Create the lock and deployment state used by retained phases."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.base = root / "retained"
        self.base.mkdir(mode=0o700)
        self.repo = Path(__file__).resolve().parents[2]
        self.source = root / "experiment.yaml"
        case = self.repo / (
            "configs/experiments/parity/qemu_k8s_image/05_kubernetes_image_classification.yaml"
        )
        self.document = yaml.safe_load(case.read_bytes())
        self.document.pop("benchmark")
        self.document["use"]["environment"] = "environment.yaml"
        self.document["infrastructure"]["network"] = {"emulation": False}
        self.environment_path = root / "environment.yaml"
        self.environment = {
            "schema_version": 1, "kind": "ContinuumEnvironment",
            "provider": {"name": "qemu", "config": {
                "base_path": str(self.base), "delete_on_exit": False,
            }},
        }
        self.capacities = (HostCapacity("local", (3, 11)),)
        username = pwd.getpwuid(os.geteuid()).pw_name
        full = self.resolve(["infrastructure", "software"])
        launch = runtime.plan(
            full, self.capacities, repo_root=self.repo, username=username,
            base_recipes={
                "k8s-main": _recipe(
                    ("playbooks/resource_manager/k8s_base_install.yml",), {},
                ),
                "endpoint-runtime": _recipe(
                    ("playbooks/resource_manager/endpoint_base_install.yml",), {},
                ),
            },
        )
        qemu = runtime.qemu
        self.domains = tuple(qemu._bound_domain(
            launch.config, launch.owner, str(UUID(int=index)), guest.name,
        ) for index, guest in enumerate(launch.guests, start=1))
        self.deployment = runtime._deployment(launch, self.domains)
        self.reserved = {guest.ip for guest in launch.guests}
        self.lock_path = self.base / ".continuum/experiment_lock.json"
        prior = self.resolve(["infrastructure"], prepare=True)
        prepared = write_lock(self.lock_path, prior)
        self.state = record_infrastructure(
            prior, prepared, self.deployment.owners, self.deployment.allocations,
            str(UUID(int=100)), self.deployment.bindings, datetime.now(timezone.utc),
        )
        write_state(prior, prepared, self.deployment.owners, self.deployment.allocations,
                    self.state)
        self.experiment = self.resolve(["software"])

    def resolve(self, targets, prepare=False):
        """Resolve the same deployment for the requested phase."""
        self.document["run"].update(targets=targets, prepare_for_resume=prepare)
        self.source.write_text(yaml.safe_dump(self.document), encoding="utf-8")
        self.environment_path.write_text(yaml.safe_dump(self.environment), encoding="utf-8")
        return resolve_experiment(self.source)


class RetainedAdmissionTests(RetainedPhaseCase):
    """Use typed receipts with mocked host admission, libvirt and guest SSH."""

    def setUp(self):
        self.enterContext(patch.object(runtime.ansible, 'admit_physical_python', return_value={}))
        super().setUp()
        self.prepared = prepare_lock(self.experiment)
        qemu = runtime.qemu
        key, trust = self.deployment.ssh_key, self.deployment.known_hosts
        key.parent.mkdir(mode=0o755)
        key.write_text("private fixture\n", encoding="ascii")
        self.pins = "".join(
            f"{binding.ip} ssh-ed25519 "
            + base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0 " + bytes([index]) * 32)
            .decode("ascii") + "\n"
            for index, binding in enumerate(self.deployment.bindings, start=1)
        )
        trust.write_text(self.pins, encoding="ascii")
        key.chmod(0o600)
        trust.chmod(0o600)
        self.events = []
        self.running = self.transient = tuple(domain.uuid for domain in self.domains)
        self.disk_drift = False
        self.ssh_error = None
        # Host ancestry is environment-owned, including sandbox UID remapping.
        self.enterContext(patch.object(runtime, "_inspect_workspace_root"))
        self.enterContext(patch.object(qemu, "_system_virsh", self.system_virsh))
        self.enterContext(patch.object(qemu, "verify_pinned_guest", self.check_ssh))
        self.enterContext(patch.object(runtime, "account_guard", self.guard))
        self.destroy = self.enterContext(patch.object(qemu, "destroy_bound_domains"))

    @contextmanager
    def guard(self):
        self.events.append("lock")
        try:
            yield
        finally:
            self.events.append("unlock")

    def system_virsh(self, _config, _owner, *args):
        self.events.append("virsh")
        if args[0] == "list":
            self.assertIn("--state-running", args)
            self.assertIn("--transient", args)
            return sorted(set(self.running).intersection(self.transient))
        domain = next(item for item in self.domains if item.uuid == args[-1])
        overlay, seed = domain.disks
        if self.disk_drift and "ssh" in self.events:
            overlay += ".foreign"
        return [
            f"<domain><uuid>{domain.uuid}</uuid><name>{domain.name}</name><devices>"
            f"<disk type='file' device='disk'><source file='{overlay}'/><target dev='vda'/></disk>"
            f"<disk type='file' device='disk'><source file='{seed}'/><target dev='vdb'/></disk>"
            "</devices></domain>",
        ]

    def check_ssh(self, config, _owner, name, ip, **_kwargs):
        self.events.append("ssh")
        self.assertTrue(config["ssh_pinned_host_keys"])
        self.assertIn((name, ip), {(row.name, row.ip) for row in self.deployment.bindings})
        if self.ssh_error:
            raise self.ssh_error

    def admit(self, **callbacks):
        """Use the same prepared intent with optional exit callbacks."""
        return runtime.admit_retained(
            self.prepared, self.capacities, repo_root=self.repo, reserved_ips=self.reserved,
            **callbacks,
        )

    def test_guarded_exit_runs_after_final_checks_and_can_teardown_once(self):
        def finish(verified, failure, teardown):
            self.assertTrue(verified)
            self.assertIsNone(failure)
            self.assertNotIn("unlock", self.events)
            teardown()
            with self.assertRaisesRegex(RuntimeError, "once"):
                teardown()
        with patch.object(runtime.qemu, "scrub_unattached_seeds"):
            with self.admit(on_guarded_exit=finish):
                self.events.append("body")
        self.destroy.assert_called_once()

    def test_guarded_exit_keeps_original_body_failure(self):
        original = KeyboardInterrupt("body")
        observed = []
        def finish(verified, failure, _teardown):
            observed.append((verified, failure, self.events[-1]))
        with self.assertRaises(KeyboardInterrupt) as caught:
            with self.admit(on_guarded_exit=finish):
                raise original
        self.assertIs(caught.exception, original)
        self.assertIs(observed[0][1], original)
        self.assertFalse(observed[0][0])
        self.destroy.assert_not_called()

    def test_replays_receipts_and_checks_exact_domains_under_guard(self):
        """Only the saved predecessor needs a plan during admission."""
        with (
            patch.object(resolved_lock, "build_plan", wraps=resolved_lock.build_plan) as build,
            self.admit() as (state, deployment, predecessor),
        ):
            build.assert_called_once_with(predecessor.experiment)
            self.assertEqual(predecessor.serialized, self.lock_path.read_bytes())
            self.assertEqual(state, self.state)
            self.assertEqual(deployment, self.deployment)
            self.assertEqual(self.events[0], "lock")
            self.assertEqual(self.events[-1], "virsh")
            self.assertIn("ssh", self.events)
        self.assertEqual(self.events[-1], "unlock")
        self.destroy.assert_not_called()

    def test_verified_exit_callback_runs_after_final_ssh_only_on_normal_body(self):
        completed = Mock(side_effect=lambda: self.events.append("complete"))
        with patch.object(runtime, "_inspect_workspace_root"):
            with self.admit(on_verified_exit=completed):
                self.events.append("body")
        self.assertLess(self.events.index("body"), self.events.index("complete"))
        self.assertEqual(self.events[-2:], ["complete", "unlock"])
        self.assertIn("ssh", self.events[self.events.index("body"):])
        completed.reset_mock()
        with patch.object(runtime, "_inspect_workspace_root"):
            with self.assertRaisesRegex(RuntimeError, "phase failed"):
                with self.admit(on_verified_exit=completed):
                    raise RuntimeError("phase failed")
        completed.assert_not_called()

    def test_post_body_disk_drift_cannot_complete_attempt(self):
        completed = Mock()
        with patch.object(runtime, "_inspect_workspace_root"):
            with self.assertRaises(RuntimeError):
                with self.admit(on_verified_exit=completed):
                    self.disk_drift = True
        completed.assert_not_called()

    def test_explicit_retained_producer_accepts_exact_stock_base_recipes(self):
        producer = self.resolve(["infrastructure"], prepare=True)
        recipes = {
            "k8s-main": _recipe(
                ("playbooks/resource_manager/k8s_base_install.yml",), {},
            ),
            "endpoint-runtime": _recipe(
                ("playbooks/resource_manager/endpoint_base_install.yml",), {},
            ),
        }
        with patch.object(runtime, "admit_hosts", return_value=self.capacities):
            launch = runtime.prepare(producer, repo_root=self.repo, base_recipes=recipes)
        self.assertEqual(len(launch.guests), len(producer.infrastructure.resources))
        self.assertFalse(launch.config["infrastructure"]["delete"])

    def test_prior_lock_must_describe_the_completed_preparation_leg(self):
        for targets in (["infrastructure"], ["infrastructure", "software"]):
            with self.subTest(targets=targets):
                prior = self.resolve(targets)
                self.assertEqual(prepare_lock(prior).resume_fingerprint,
                                 self.state.resume_fingerprint)
                write_lock(self.lock_path, prior)
                with self.assertRaisesRegex(ValueError, "prior lock"):
                    with self.admit():
                        self.fail("wrong prior leg admitted")
        self.assertNotIn("virsh", self.events)

    def test_changed_predecessor_bytes_stop_before_guest_verification(self):
        """Refuse a lock that could never start a retained attempt."""
        changed = self.lock_path.read_bytes() + b" "
        self.lock_path.write_bytes(changed)
        with self.assertRaisesRegex(ValueError, "prior lock"):
            with self.admit():
                self.fail("noncanonical prior lock admitted")
        self.assertNotIn("virsh", self.events)
        self.assertNotIn("ssh", self.events)
        self.assertEqual(self.lock_path.read_bytes(), changed)
        self.destroy.assert_not_called()

    def test_prior_teardown_intent_rejects_leftover_guests(self):
        self.environment["provider"]["config"]["delete_on_exit"] = True
        prior = self.resolve(["infrastructure"], prepare=True)
        self.assertEqual(prepare_lock(prior).resume_fingerprint, self.state.resume_fingerprint)
        write_lock(self.lock_path, prior)
        with self.assertRaisesRegex(ValueError, "prior lock"):
            with self.admit():
                self.fail("teardown-requested guests admitted")
        self.assertNotIn("virsh", self.events)

    def test_incompatible_prior_lock_fails_even_with_matching_typed_state(self):
        self.document["infrastructure"]["clusters"][0]["resources"]["vms"]["spec"]["cores"] = 4
        write_lock(self.lock_path, self.resolve(["infrastructure"], prepare=True))
        with self.assertRaisesRegex(ValueError, "prior lock is incompatible"):
            with self.admit():
                self.fail("incompatible prior lock admitted")
        self.assertNotIn("virsh", self.events)

    def test_extra_base_address_is_not_part_of_retained_workload_reservation(self):
        self.reserved.add("192.0.2.5")
        with self.assertRaisesRegex(ValueError, "exact workload addresses"):
            with self.admit():
                self.fail("inexact address reservation admitted")
        self.assertEqual(self.events, [])

    def test_guest_ssh_failure_preserves_receipts_and_domains(self):
        self.ssh_error = RuntimeError("Cannot verify pinned QEMU guest identity")
        lock_before = self.lock_path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "Cannot verify pinned QEMU guest identity"):
            with self.admit():
                self.fail("SSH identity failure admitted")
        self.assertEqual(self.events[-1], "unlock")
        self.assertEqual(self.lock_path.read_bytes(), lock_before)
        self.destroy.assert_not_called()

    def test_unchanged_name_cannot_substitute_for_missing_or_persistent_uuid(self):
        for attr in ("running", "transient"):
            with self.subTest(inventory=attr), patch.object(
                self, attr, (str(UUID(int=99)), *getattr(self, attr)[1:]),
            ):
                with self.assertRaisesRegex(RuntimeError, "running transient"):
                    with self.admit():
                        self.fail("replacement or persistent domain admitted")
        self.assertNotIn("ssh", self.events)
        self.destroy.assert_not_called()

    def test_disk_drift_after_pinned_ssh_never_yields_or_tears_down(self):
        self.disk_drift = True
        with self.assertRaisesRegex(RuntimeError, "Protected QEMU domain"):
            with self.admit():
                self.fail("changed disk identity admitted")
        self.assertIn("ssh", self.events)
        self.destroy.assert_not_called()

    def test_pin_file_must_cover_exact_ips_once_with_distinct_keys(self):
        trust = self.deployment.known_hosts
        first, second, *others = self.pins.splitlines()
        duplicated_key = second.split()[0] + " " + " ".join(first.split()[1:])
        for lines in ([first, first, *others], [first, duplicated_key, *others],
                      [first, *others], [first, second, *others, "unexpected row"]):
            with self.subTest(lines=len(lines)):
                trust.write_text("\n".join(lines) + "\n", encoding="ascii")
                with self.assertRaisesRegex(RuntimeError, "known_hosts"):
                    with self.admit():
                        self.fail("invalid SSH trust admitted")
        self.assertNotIn("ssh", self.events)

    def test_key_must_be_private_regular_owner_file_with_one_link(self):
        key = self.deployment.ssh_key
        key.chmod(0o640)
        with self.assertRaisesRegex(RuntimeError, "private retained QEMU file"):
            with self.admit():
                self.fail("group-readable key admitted")
        key.chmod(0o600)
        key.with_name("linked").hardlink_to(key)
        with self.assertRaisesRegex(RuntimeError, "private retained QEMU file"):
            with self.admit():
                self.fail("hard-linked key admitted")
        self.assertNotIn("ssh", self.events)
