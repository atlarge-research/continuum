---
name: continuum-research-scripts
description: Use when working with Continuum research projects, reproducing selected figures or investigating archived study drivers.
---

# Continuum research scripts

Start with `AGENTS.md`, the selected case in `docs/development/reproduction_inventory.md` and the matching guide in `docs/projects/`. Maintained studies under `projects/` run the ordinary CLI and read saved results. See `docs/development/configuration_inventory.md` for the conditions on retiring older helpers.

- Follow the [workflow crosswalk](../../../docs/development/reproduction_inventory.md#legacy-workflow-crosswalk). Inspect archived drivers with `git show 6879a426:scripts/replicate_paper.py` or `git show 6879a426:scripts/replicate_model.py`. They used historical CFGs, assumed a working directory and could launch experiments even with a resume flag.
- Prefer analysis of preserved outputs. Preserve attribution, settings, limitations and failed runs. Never infer current execution support from old commands. The [Figure 1 helper](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/scripts/fig1.py) assumed a Google Cloud CSV. [Archived Kata runners](https://github.com/atlarge-research/continuum/tree/862b42139564b959596f762fe848b57ddd124c9e/scripts/kata) invoked legacy CFGs and moved generated logs.
- Run the project guide’s offline commands and focused tests. Follow continuum-test-workflows for broader checks and continuum-smoke-host-runner for authorized live validation. Keep generated plots, CSVs, logs and private inputs out of commits unless explicitly requested.
