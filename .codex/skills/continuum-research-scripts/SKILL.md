---
name: continuum-research-scripts
description: Use when working with Continuum's legacy scripts/replicate_model.py and scripts/replicate_paper.py or investigating archived study drivers.
---

# Continuum research scripts

Start with `AGENTS.md`, the selected case in `docs/development/reproduction_inventory.md` and the matching guide in `docs/projects/`. Maintained studies under `projects/` run the ordinary CLI and read saved results. See `docs/development/configuration_inventory.md` for the conditions on retiring older helpers.

- Read `scripts/replicate_model.py` and `scripts/replicate_paper.py` before use. Check working-directory changes, hard-coded CFG inputs, subprocesses, output paths and assumptions about historical CSV and log formats. A resume flag can still launch missing experiments.
- Prefer analysis of preserved outputs. Preserve attribution, settings, limitations and failed runs. Never infer current execution support from old commands. The [Figure 1 helper](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/scripts/fig1.py) assumed a Google Cloud CSV. [Archived Kata runners](https://github.com/atlarge-research/continuum/tree/862b42139564b959596f762fe848b57ddd124c9e/scripts/kata) invoked legacy CFGs and moved generated logs.
- Test code changes offline with `python3 -m py_compile scripts/replicate_model.py scripts/replicate_paper.py` and focused unit tests. Follow continuum-test-workflows for broader checks. Use continuum-smoke-host-runner only for authorized live validation. Keep generated plots, CSVs, logs and private inputs out of commits unless explicitly requested.
