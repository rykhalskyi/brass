# Eval pilot data

This directory holds the Phase 6 evaluation foundation data:

- `bugfix_cases.yaml` — end-to-end workflow cases.
- `agent_cases.yaml` — golden-input agent cases (planner pilot).
- `definitions/` — declarative eval definitions.
- `agents/` — local agent cards needed for pilot agent/workflow runs.
- `prompts/` — local prompt markdown for pilot agents.
- `workflows/` — evaluation variant of `bug_fix_local` (workspace-prepared,
  no intake/clone/publish/review side effects).

## Validate

```bash
uv run python scripts/bugfix_eval.py validate \
  tests/eval/definitions/planner_local_pilot.yaml \
  --agents-dir tests/eval/agents

uv run python scripts/bugfix_eval.py validate \
  tests/eval/definitions/bug_fix_local_pilot.yaml \
  --agents-dir tests/eval/agents \
  --workflows-dir tests/eval/workflows
```

## Run planner agent pilot

```bash
uv run python scripts/bugfix_eval.py run \
  tests/eval/definitions/planner_local_pilot.yaml \
  --agents-dir tests/eval/agents \
  --prompts-dir tests/eval/prompts \
  --repeat 3 \
  --out eval-results/planner-pilot
```

Useful options:

```bash
# single case
--case planner_local_python_empty_username

# only train or holdout cases
--split train

# validate + preflight only (no model calls)
--dry-run

# override model alias
--model qwen2.5-7b-cpp

# more repetitions
--repeat 5
```

## Run workflow pilot

Workflow evals run the prepared workspace through the eval variant of
`bug_fix_local` (capsule build → planner_local → developer_local). For local
development the sandbox backend must be explicitly allowed:

```bash
uv run python scripts/bugfix_eval.py run \
  tests/eval/definitions/bug_fix_local_pilot.yaml \
  --agents-dir tests/eval/agents \
  --prompts-dir tests/eval/prompts \
  --workflows-dir tests/eval/workflows \
  --allow-local-sandbox \
  --dry-run
```

Remove `--dry-run` to run the live workflow eval.

Results are written to `eval-results/<eval-id>-<timestamp>-<suffix>/`
(`run.json`, `attempts.jsonl`, `summary.md`) unless `--out` is supplied. An
existing non-empty `--out` directory is rejected unless `--force` is passed.
