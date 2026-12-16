# Agent Orchestrator

The CLI runs a reviewed plan on a single Unix host. Each task gets a detached
Git worktree. The coordinator reserves paths and schedules independent tasks
in parallel. A separate worktree checks each proposed change against all
previously accepted changes. Only after every check passes does the CLI create
a local `agents/NAME` branch. It never pushes that branch.

## Run on this repository

Use the [Python environment from setup](README.md#start) and configure Git
author identity. Run from the repository root. Read the
[example configuration](orchestrator.example.json) first. It uses Codex and
Claude Code and can incur provider charges. Use a separate, trusted config
file for other repositories and replace the checks with their test commands.

```sh
config="$PWD/agents/orchestrator.example.json"
draft="$HOME/Projects/scion-draft-01"
session="$HOME/Projects/scion-run-01"
./agents/orchestrate --repo "$PWD" --root "$draft" --config "$config" \
  --goal "Add a task-count summary to the board and cover it with tests"
cat "$draft/plan.json"
```

The planner only drafts tasks. Check the titles, workers and allowed paths.
You can supply a hand-written plan instead and skip the planner entirely.

```json
[
  {"id":"summary","worker":"engineer","paths":["agents/coordinator.py"],
   "title":"Add counts by state to the task board"},
  {"id":"coverage","worker":"tester","paths":["agents/test_agents.py"],
   "title":"Test summary counts across reserve and release","depends_on":["summary"]}
]
```

Validate first. The first command does not start workers or create a run directory.
The second authorizes execution and automatic acceptance of tested patches
on a new local branch.

```sh
./agents/orchestrate --repo "$PWD" --root "$session" --config "$config" \
  --plan "$draft/plan.json"
./agents/orchestrate --repo "$PWD" --root "$session" --config "$config" \
  --plan "$draft/plan.json" --accept-tested summary-01 --jobs 2
git diff HEAD...agents/summary-01
```

Each run needs a fresh directory outside the source checkout. The default
base is committed HEAD. Use `--base` to pin another revision. Only reviewed
plans of 1–100 tasks are supported. List dependencies before their consumers.
Use unique short task IDs without the reserved `verify-` prefix. Every worker
must produce a nonempty patch under the declared files or directory prefixes.
Avoid jobs that depend on the same file without declaring an explicit order.

## Providers and checks

- `codex` runs Codex CLI in read-only mode for planning and workspace-write mode
  for editing. `claude` uses Claude Code in print mode with file tools.
  Claude's optional `max_budget_usd` applies per invocation.
- For a local Codex OSS worker, use
  `{"driver":"local","provider":"ollama","model":"installed-model-name"}`
  with a running local provider. Cloud and local workers can specify `model`.
- `{"driver":"command","argv":["/absolute/path/to/worker"]}` runs a trusted
  executable with the prompt on stdin. A planner must print a JSON array.
  A worker must edit its checkout and exit successfully. No shell is added.
- Set one to five mandatory checks as argument arrays. Each runs in a candidate
  checkout with changes staged. A nonzero exit, timeout or modification of
  staged or tracked content fails the run. The same timeout applies separately
  to each provider and check (default 600 seconds, range 1–1200).
- The plan cannot define executables. Only use trusted agents, configs, tests
  and repositories. Workers share Git objects. Worktrees
  separate working files and share the same operating system permissions. Review the final diff before merging.

## Monitoring and recovery

Read `.run.json` or start the [MCP server](README.md) with the same repo and
session root and call `run_status`. Monitor the run through read-only tools.
Avoid manual changes to reservations or worktrees during execution.
Each task has a worker log, an error stream and numbered check logs.
Keep this directory private. Costs cover only workers reporting
`total_cost_usd`. Missing costs are unknown. Planner usage is separate.
No global spending limit is enforced.

A failed run keeps diagnostics and worktrees. Previously tested tasks may have
local commit IDs in the report. The integration branch remains unpublished.
Review the error, update the plan and use a new directory to retry. Archive any
needed patches before removing individual worktrees with Git. There is no
background daemon or automatic restart. This version targets Git worktrees.
Use the [patch bridge](README.md#example-session) for native Scion transfers.

## Offline verification

```sh
target/agents-env/bin/python -m unittest discover -s agents -v
```

The orchestration tests use disposable repositories and local Python workers.
The separate native bridge test is documented in the agent guide.

### Recover an interrupted run

Set `"retries": 1` or `2` in the operator config to repeat a failed worker
command only when its checkout still has no changes, including ignored artifacts. Default is zero.
Each attempt has its own log. Scope violations and check failures require
inspection. A retry may incur another provider charge.

After a stop or failure, use the same config and a new directory and branch.
Omit `--accept-tested recovered` to validate without launching anything.

```sh
agents/orchestrate --repo "$PWD" --root "$HOME/Projects/scion-live/recovered" \
  --config agents/codex.json --resume-from "$HOME/Projects/scion-live/previous" \
  --accept-tested recovered
```

This reuses the tested prefix pinned under `refs/scion/checkpoints/`.
Successful runs release their own temporary ref. Unverified tasks run again from that prefix. Old workspaces stay available.
The local operator must trust the run directory and config. Hashes detect
accidental mismatches, they are not signatures. Runs created before checkpoint
support cannot be resumed. If all tasks already passed, inspect the pinned
commit manually before publishing.

### Independent review

Add `"reviewer": {"driver":"codex"}` to opt into one extra provider call
before branch creation. Codex reviews the full integration diff in a separate
read-only checkout, including the tested prefix on resume. A command adapter
must be trusted and print only `{"approved":true,"findings":[]}` for approval.
A refusal, nonempty findings, invalid output or checkout edit blocks publication.
See `.run.json` under `review` for the decision and separately reported usage.
The reviewer does not replace tests or the operator's merge decision.

### Disposable verification checkouts

Set `"cleanup_verified": true` to remove clean verification and review
worktrees after successful publication. Worker checkouts, logs and patches
stay in place. Extra files (including ignored build products) cause retention.
See `cleanup` in the run record. For Python checks use `python -B` to avoid
leaving bytecode. Failed runs keep their worktrees.

### Admission limits

An optional `"limits": {"tokens": 500000, "seconds": 900, "cost_usd": 5}`
checks usage before the next wave, retry or review. Pick only the keys your
provider supports. Missing required usage stops further calls. Tokens include
input and output, cached input is not added twice. The web planner's usage
counts when supplied. Separate CLI drafts and previous runs are excluded.
A resumed run receives a fresh allowance. These limits cannot interrupt a
running provider call or account for unfinished parallel peers. A wave can
overshoot. Use a provider spending cap when a strict ceiling is required.

### Function changes

The task's symbols map and patch panel summarize Python and Rust function
definitions using Tree-sitter on the base and candidate Git objects. This is
a textual comparison of parsed definitions. It does not detect every semantic
change or replace path reservations. Null means unavailable, including syntax
errors and files over 1 MB. At most 100 supported paths are compared.
