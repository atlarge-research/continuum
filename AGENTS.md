# Continuum repository guidelines

Continuum provisions cloud, edge and endpoint resources, installs software and benchmarks workloads. Work from the root of the existing checkout unless the user requests a separate one. Check the branch, HEAD, worktrees, status and user constraints before editing. Preserve concurrent changes.

[Documentation index](docs/README.md) · [Current work](docs/rework_kickoff.md#current-position)

## Continuum 1.0

Deliver one small, reliable framework and usable research and teaching projects. Researchers and students must be able to configure infrastructure, install software, run workloads, collect measurements and manage the experiment lifecycle independently through the ordinary CLI. Keep the framework understandable, maintainable and extensible.

Each selected research project runs its [agreed cases](docs/development/reproduction_inventory.md) with the original methods and standard tools and regenerates analyses, figures and tables from new measurements. Explain differences, missing results and limitations. Matching published values, trends or conclusions, statistical reconfirmation and improving the methods are outside the general goal. Teaching exercises use the same framework.

Prioritize missing capabilities and project outcomes, then concrete defects, integration problems and release blockers, then agreed simplification, documentation and release requirements. When blocked, advance another independent release requirement. Defer optional refinements. Report progress through working capabilities, usable projects, reproducible outputs and remaining blockers.

Use representative runs and reuse applicable evidence. Preserve agreed coverage, explicit repetitions, accepted limits, safety, cleanup, regressions and [formal acceptance](docs/development/rework_milestone_release_plan.md). Require explicit maintainer approval for new research questions, verification objectives or release criteria. A plan, test or review cannot create these obligations. Apply the [engineering principles](docs/development/rework_plan_stack.md#locked-boundaries) to reviews as well as implementation.

Move on when the feature works for its agreed purpose, relevant checks pass and its limitations are understood and documented. Reopen it only for an actual defect, regression, relevant dependency change, integration problem or explicit scope change.

## Start with the rework plan

Resume from this checkout’s tracked [rework plan](docs/rework_kickoff.md). Old session notes and dated receipts provide historical evidence only. They cannot assign work or renew approvals.

- **Implementing a change** — Read the [current position](docs/rework_kickoff.md#current-position), your [packet](docs/rework_kickoff.md#implementation-packets) and its linked contract and evidence. Check prerequisites against code and failed runs. Identify the agreed user-facing outcome that remains incomplete. Determine the smallest implementation and verification needed to complete it. Keep focused regression tests for concrete defects.
- **Planning or reassessing scope** — Read the [whole plan](docs/rework_kickoff.md), [engineering principles](docs/development/rework_plan_stack.md), [selected cases](docs/development/reproduction_inventory.md#br23-projects-and-case-manifest) and [approval gates](docs/development/rework_milestone_release_plan.md). Compare the [inventory](docs/development/configuration_inventory.md) and [evidence limits](docs/development/rework_release_handoff.md) before changing direction.

## Change and review

For nontrivial implementation or documentation, define exact files and acceptance checks. Obtain independent read-only subagent review before editing and again on the complete uncommitted change, including new files. Scale reviewer count to risk. Reviewers must never edit. Trivial typos and mechanical one-line corrections can skip this loop unless they affect a sensitive contract.

Adjudicate findings by evidence. Fix material in-scope correctness, security, maintainability, evidence and requirement issues. Repeat affected planning, validation and review after material changes until no actionable issues remain. Avoid speculative abstractions and unrelated churn. Review grants no authority for destructive, privileged, external or certification actions.

In the feature commit, replace the matching plan row’s result with the check, observed outcome and remaining limit. Keep raw runs [privately](docs/rework_kickoff.md#private-results). Add a source or locator when another agent needs it. Update an existing guide only when a decision changes how someone should work. Keep session logs and separate release reports out of the documentation. Use one physical line per Markdown paragraph.

## MCS physical validation

The user grants standing approval to run task-relevant physical validation on the group's MCS cluster whenever the user has authorized a time budget for the task. A general task time budget qualifies. Within that budget, proceed with normal-user preflights, test workloads and cleanup of guests created by those tests without asking again. Record the hosts, source revision, exclusive runtime roots, address allocation and ownership checks before launch. Preserve unrelated workloads and evidence. Honor any narrower task constraint and any required platform approval. Operations outside the test allocation, privilege changes, shared service changes, cloud spending, publication and merging require separate authority. Plan [host selection and setup](docs/guides/smoke_runner_isolation.md#planning-physical-runs-on-mcs) proactively. Run independent work across projects in parallel by default when safe and useful. Advance independent implementation during long runs. Keep physical coordination, integration, quality checks and commits with the coordinating agent.

For this merge, the coordinating agent assigns and records non-overlapping static MCS guest and base address blocks across the shared network using the existing allocation records, configurations and admission receipts. Check inventory, ARP and ping proportionally and fail on detected conflicts. Missing ping responses alone provide insufficient availability evidence. Continuum consumes explicit configuration and preserves deterministic mapping. Keep address discovery, pool searching and distributed allocation outside Continuum. Cloud addresses come from the provider.

Ubuntu 22.04 is the physical-host baseline for this merge. Guest-image qualification remains separate. Continue development before the reviewed near-end node4 maintenance checkpoint, when the user will upgrade node4 from 20.04 to 22.04. At that checkpoint, the reviewed implementation branch may be pushed as a source backup. Preserve the existing durable evidence and concise resume instructions, pause for maintenance and resume after user confirmation. Verify actual Continuum workflows on the upgraded host and refresh affected acceptance evidence. Ubuntu 24.04 physical-host and mixed 22.04/24.04 qualification are deferred.

## Layout and checks

Use `continuum.py`, `input/configuration/` and `modules/` for the normal path. Check callers in `infrastructure/`, `resource_manager/` and `application/` during cutover. Workloads, studies, profiles and automation live under `applications/`, `projects/`, `configs/`, `playbooks/` and `roles/`. Legacy CFGs are historical. The Mahimahi role fetches into `<base_path>/.continuum/mahimahi`. Leave any root checkout alone unless explicitly targeted.

Use Python 3.12 with `python3 -m pip install -r requirements.txt` for execution or `python3 -m pip install -r requirements-dev.txt` for development. See the [walkthrough](docs/guides/developer_walkthrough.md) and applicable `.codex/skills/`. Target checks to the change and group broad audits at meaningful integration points.

- Routine edit — run the affected offline test, for example `python3 -m unittest tests.integration.test_example_configs`, and applicable lint.
- Documentation — run `python3 scripts/test/check_docs_paths.py` and independently check changed support and release claims against the source revision, configuration, native evidence and limitations.
- Broad verification — `scripts/test/run_cloud_static_audit.sh` checks documentation paths and runs combined test discovery. Add `--extended` for release preparation.

Use `unittest` classes ending in `Tests` in `test_*.py`. Live runner helpers stay under `scripts/test/support/`. Suite and config execution can create VMs. Follow the [testing strategy](docs/guides/operational_testing_strategy.md) and host guide first.

Prefer four spaces, snake_case and 100 columns in Python. Use lowercase Ansible variables and deterministic YAML up to 160 columns. Run applicable `pylint --rcfile=sysconfig/pylintrc <path>` and `yamllint -c sysconfig/yamllint.yml <path>`.

Use short focused commit subjects. Describe behavior, affected providers and configs, commands, limitations and related issues in reviews. Document defaults, provider assumptions and required secret names. Keep credentials, keys, machine overrides, logs, temporary files, VM images and private evidence out of Git.
