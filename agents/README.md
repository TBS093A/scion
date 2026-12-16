# Scion agent workspaces

This optional stdio MCP server manages working directories on a single Unix host.
Use it with a local Git repository, an authenticated Scion endpoint, or both.
Agents edit files through their own filesystem tools. Give them access to the
returned working directories on the same host.

For parallel execution, dependency scheduling and tested Git branches, see the
[Agent Orchestrator guide](ORCHESTRATOR.md).

Use [Mission Control](MISSION.md) for a local dashboard, task graph and run controls.

## Start

From the checkout containing this server, use Python 3.11+ and Git 2.40+.

```sh
python3 -m venv target/agents-env
target/agents-env/bin/python -m pip install -r agents/requirements.txt
./agents/run --repo "$PWD" --root "$HOME/.local/share/scion-agents/demo"
```

The last command waits for an MCP client on stdin. For everyday use, configure
your client to launch it instead. For example, adapt these absolute paths
to the machine running the client.

```toml
[mcp_servers.scion_agents]
command = "/home/me/Projects/scion/agents/run"
args = ["--repo", "/home/me/Projects/scion", "--root", "/home/me/Projects/scion-workspaces"]
```

Choose a private, initially empty root **outside** the source repository.
Reuse it to share the registry across clients. Use a separate root per project
and Scion endpoint. The launcher prefers the local debug build of `scion`
and otherwise uses PATH. For native checkouts, build with
`cargo build --locked -p scion-cli`, then follow the [login instructions](../README.md#use)
and supply the endpoint and CA settings to the server process. Git-only
workspaces need no Scion service.

## Example session

1. Call `workspace_create` with
   `{"name":"parser","task":"Handle empty input","backend":"git","revision":"HEAD"}`.
   Use the returned absolute `path` as the agent's working directory.
   Each Git checkout is detached at a resolved commit. The default revision is
   `main`. Use `backend: "scion"` for a native checkout of a Scion revision.
2. Create a second workspace named `review` on a matching base. Edit a file in
   `parser`. Call `workspace_list` to see changed paths and overlaps.
   Overlaps flag identical path names across workspaces. Two edits to different
   lines may still merge cleanly. Check per-workspace errors before relying on
   the report.
3. Call `patch_preview` with `{"source":"parser","target":"review"}`.
   Inspect the local file at `patch` before applying. Omitting the target
   only exports the patch. A supplied target must pass `git apply --check`.
4. Call `patch_apply` with the same names and the returned `sha256`.
   The server recomputes the patch, checks the digest and tests applicability
   again. Changes stay unstaged in the receiving directory. Run tests there
   and use the normal Git or Scion commands to commit and submit changes.

## Coordinate multiple agents

Each MCP process using the same private root shares a persistent queue in
`.tasks.json`. The workspace description is independent of task assignment.
Create workspaces first, then use these MCP calls for a handoff.

| Tool | Example arguments |
| --- | --- |
| `task_create` | `{"task_id":"parser","title":"Fix parser","paths":["src/parser"]}` |
| `task_create` | `{"task_id":"review","title":"Review fix","paths":["src/parser/test.rs"],"depends_on":["parser"]}` |
| `task_list` | `{}` |
| `task_claim` | `{"workspace":"parser","agent":"worker-1","ttl":900}` |
| `task_update` | `{"task_id":"parser","action":"renew","lease":"<token from claim>","ttl":900}` |
| `task_update` | `{"task_id":"parser","action":"complete","lease":"<token from claim>","note":"Patch ready in parser. Run parser tests."}` |
| `task_claim` | `{"workspace":"review","agent":"worker-2","task_id":"review"}` |

- Task IDs are unique. Dependencies must already exist and must all reach
  `done` before the dependent task is available. Completing a task records
  the owner's decision. Transfer files separately using the patch tools.
- Declare literal, case-sensitive paths relative to the project root without
  globs or trailing slashes. A directory covers its descendants. On the board,
  `planned_overlaps` includes unfinished tasks even if they are ordered by
  dependencies. A planned overlap alone does not block the first claim.
- `task_claim` selects the oldest ready task unless given an ID. Check
  `claimed` before editing. A workspace can own one running task at a time.
  Tasks with unmet dependencies or active path conflicts are `blocked`.
  See `waiting_for` and `conflicts` for the reasons.
- Keep the returned lease token private. Renew before `expires_at` (Unix
  seconds). The default duration is 900 seconds, with a range of 30–86400.
  Use `release` to requeue work or `complete` to finish. Both accept a note.
  After expiry, stop editing and reclaim before continuing. A new owner
  should check the previous workspace for unfinished changes.
- The coordinator serializes assignments on one machine with a process lock.
  It does not start models or prohibit filesystem writes or patch transfers.
  `workspace_list.scope_warnings` compares current changed paths with active
  reservations. It can flag pre-existing changes, including changes waiting
  for handoff. Inspect reported workspace errors as well.

`Coordinator.board()` and the MCP `task_list` tool return the same board response.
The additive `state_counts` field summarizes the states of the returned `tasks`
at the response's `as_of` timestamp (Unix seconds). It always includes `ready`,
`blocked`, `running`, and `done`, using zero for states with no tasks, including
on an empty board. The counts sum to the number of tasks. The existing `tasks`,
`planned_overlaps`, and `as_of` fields are retained.

Completed tasks count as `done`; unfinished tasks with an unexpired lease count
as `running`. Other tasks count as `blocked` when they have unmet dependencies
or path conflicts with active reservations, and as `ready` otherwise. A planned
overlap alone does not make a task `blocked`. At or after lease expiration, the
task stops counting as `running`, no longer reserves its paths, and is evaluated
as `ready` or `blocked` using the same dependency and conflict rules. Its task
view includes `expired: true`; expiration is not a separate state.

For example, at `as_of: 140`, `parser` is running and `review` is blocked by both
its dependency on `parser` and their overlapping paths. The `docs` lease expired
at 140, so it is ready again. There are no completed tasks:

```json
{
  "tasks": [
    {
      "id": "parser",
      "title": "Fix parser",
      "paths": ["src/parser"],
      "depends_on": [],
      "created_at": 100,
      "workspace": "parser",
      "agent": "worker-1",
      "expires_at": 1000,
      "state": "running"
    },
    {
      "id": "review",
      "title": "Review fix",
      "paths": ["src/parser/test.rs"],
      "depends_on": ["parser"],
      "created_at": 101,
      "state": "blocked",
      "waiting_for": ["parser"],
      "conflicts": {"parser": ["src/parser/test.rs"]}
    },
    {
      "id": "docs",
      "title": "Update documentation",
      "paths": ["docs"],
      "depends_on": [],
      "created_at": 102,
      "expires_at": 140,
      "expired": true,
      "previous_workspace": "docs",
      "previous_agent": "worker-3",
      "state": "ready",
      "waiting_for": [],
      "conflicts": {}
    }
  ],
  "planned_overlaps": {"src/parser": ["parser", "review"]},
  "as_of": 140,
  "state_counts": {"ready": 1, "blocked": 1, "running": 1, "done": 0}
}
```

## Scope and storage

- This bridge transfers file changes including binary patches in either
  direction. It does not synchronize refs, authorship, history, submodules
  or Git LFS objects. For one-way history migration use `scion-import`.
- Git snapshots include commits since creation, local edits and non-ignored
  new files. Review patches for sensitive content. A native checkout keeps a
  local Git snapshot of its initial files, excluding Scion metadata. Budget
  disk space for that copy. Export native edits before committing or changing
  the base. The adapter rejects a moved Scion base.
- Only use trusted local repositories and agents. Separate directories prevent
  accidental edits to another working copy. They share OS permissions and
  Git worktrees share objects and refs. The lock serializes MCP operations
  across processes. Pause direct edits during a transfer.
- The server provides no shell, commit, land, push or deletion tool. Metadata,
  snapshots and patches persist under the workspace root. After preserving
  your work, remove a Git checkout with `git worktree remove /path/to/work`
  from the source repository. Review and archive the corresponding workspace
  directory outside the pool. For Scion, archive the whole workspace after
  checking its status. A failed checkout may leave a partial directory.

## Tests

```sh
target/agents-env/bin/python agents/test_agents.py -v
SCION_AGENTS_PYTHON="$PWD/target/agents-env/bin/python" \
  cargo test --locked -p scion-cli --test agent_bridge -- --ignored
```

The first command launches a real stdio client and server against disposable
Git repositories. The second runs the native Scion → Git → Scion test with the
CLI binary and an ephemeral TLS test cluster. It requires the normal Rust build
prerequisites including protoc. No persistent database or GitHub login is needed.
