# Scion Mission Control

Use the [agent Python environment](README.md#start). The dashboard runs on
the same Unix host as the orchestrator and binds to 127.0.0.1 by default.

## Local demo

From the checkout root run the following command.

```sh
./agents/mission --root "$HOME/Projects/scion-missions" --demo
```

Open http://127.0.0.1:8765 on that host or use the following tunnel from
your workstation. Replace void with your SSH host. Use the same port on
both sides and the numeric loopback URL.

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8765:127.0.0.1:8765 void
```

The first demo run creates a tiny Git project under the chosen directory.
Six deterministic Python jobs implement and test a shopping cart. They
make no model calls. Later starts reuse run history. The demo needs no
Scion database or cloud credentials.

## Goal planning and direct access from Windows

Run the following on the Unix host from the Scion project. Replace the example
client address with the Windows machine's current IPv4 address. Use a dedicated
run directory for each project.

```sh
./agents/mission --goals --repo "$PWD" --root "$HOME/Projects/scion-live" \
  --config agents/codex.json --port 8766 --bind 0.0.0.0 --allow-client 192.0.2.10
```

Open the host's numeric IPv4 address on port 8766. The wildcard listener requires
an explicit client address. Loopback and the listed client addresses can use
the API. If DHCP changes a client address, restart with the updated address.
Access is based on the source IP. This is plain HTTP with no user login.
Only use this mode on a trusted private network. For encrypted access, omit
the bind and client options and use the SSH tunnel above with port 8766.

Enter a goal and confirm the planning call. Codex reads a separate Git
checkout. Review the proposed graph, paths and workers before starting it.
Each draft is valid for one launch on the exact Git commit used by the planner.
Submitting another goal replaces the draft. Planning and execution can consume
model quota. The sample config uses Codex exclusively and checks staged Git
whitespace plus the Python agents test suite. Add project-specific checks for
other changes. Restarting the server clears pending approvals but preserves
run history and draft files under the run directory.

## Reviewed plans

For real work, prepare a [trusted configuration and reviewed task plan](ORCHESTRATOR.md).
Use a separate directory per repository and mode. This example uses a
different port so the demo can stay open.

```sh
./agents/mission --port 8766 --repo "$PWD" --root "$HOME/scion-live-runs" \
  --config /path/to/approved-config.json --plan /path/to/reviewed-plan.json --jobs 2
```

In fixed-plan mode the server loads one plan and configuration at startup. The browser can
start that plan against committed HEAD, but cannot supply commands or pick a
repository. Review the confirmation before launching. Real workers may incur
charges. Missing cost reports appear as a dash. Partial sums cover only
workers that reported costs. Keep this dashboard on a trusted single-user
host. It has no login and local programs can control it. Avoid public proxies.

## Controls

- **Nowy przebieg** starts a fresh run. The server allows one active run at a time.
- **Wstrzymaj** pauses at a checkpoint after the active wave or integration check.
  **Wznów** resumes. **Zatrzymaj** requests a stop at the next checkpoint,
  preserving worktrees and withholding the final branch. The current workers
  may still finish and incur costs. Long pauses count toward the 24-hour lease.
- Click a graph node or task number to inspect details and the first 64 KiB
  of its patch. Each run has its own directory, report and logs. Only fully
  tested runs produce a local agents/run-* branch. Nothing is pushed.
- History survives server restarts. Interrupted runs are visible but cannot
  resume after shutdown. Inspect the worktrees before starting another run.

### Multiple projects

Use `agents/mission --root /srv/scion-runs --projects /srv/registry.json`
with a trusted local manifest. Paths resolve from its directory.

```json
{
  "service": {"repo":"service", "config":"service/agents/codex.json"},
  "client": {"repo":"client", "config":"client-config.json"}
}
```

The selector reloads the dashboard with a project ID. The server accepts
only listed IDs in X-Scion-Project and requires one for control requests.
Each ID gets an independent history, draft, lock, worker pool and job limit
under the run root. Do not reuse IDs for other repositories. All allowed
clients can access all registered projects. Use separate servers for
different access policies. Single-project flags retain their old layout.

### Recover a failed mission

For a compatible interrupted or failed run with pending tasks, select
**Przygotuj wznowienie** in the live history. The server verifies the
checkpoint locally, without another planner call. Inspect the remaining
tasks and pinned base, then approve the new draft. Previous approvals cannot
start it. A resumed run has a new allowance. A pending draft must first be
resolved. See [checkpoint requirements](ORCHESTRATOR.md#recover-an-interrupted-run).

### Agent Memory

In live goal mode, open **Pamięć projektu**. Record a decision or a lesson.
A lesson links to the selected run when available. The project keeps up to
12 entries of 350 characters each. Use **Usuń** to retire an entry. To
change notes while a draft is ready, discard the draft first. Planning may
incur a new charge.

Before planning, the confirmation dialog shows the notes that will be sent.
If another client changes the list before confirmation, the request fails.
The list stays locked through planning, approval and execution. Every planner
and worker prompt includes the entries as historical JSON context. Recovery
uses the current notes with fresh approval. Reviewer prompts, demo mode and
standalone CLI runs are independent of this feature.

The live server stores notes in a private file named `.agent-memory.json`
under each project's mission root, outside the repository. The run report
records note IDs. No logs, model answers or diffs are automatically promoted
to project memory. Only save text suitable for all allowed dashboard clients
and configured providers. Avoid secrets. Removing a note affects future calls.
It cannot erase copies in existing plans, logs or provider histories.

HTTP clients use the existing protected POST /control endpoint. Actions
`remember` (kind decision or lesson, text, optional source run ID) and
`forget` (note ID) update memory. Pass the ordered array of IDs from
GET /state as `memory_ids` with the plan action. An omitted list means empty.

### Preview model assignments

With [Smart Scheduler](ORCHESTRATOR.md#smart-scheduler) enabled, the dashboard
shows assignments, historical results and relative cost classes before
approval. Expand **Porównaj oceny** to compare eligible models.
The start dialog includes the selected models. A run stores the decisions
in its local report.

Select a historical run and choose **Symuluj przydział** to re-evaluate
its saved plan under the current policy. This reads project history and
local availability without calling a model, creating a worktree or modifying
the earlier run. Use **Wróć do historii** to exit the preview. The API uses
POST /control with action `simulate` and the run ID under `id`.
