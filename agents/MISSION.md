# Scion Mission Control

Use the [agent Python environment](README.md#start). The dashboard runs on
the same Unix host as the orchestrator and binds to 127.0.0.1 only.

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

## Reviewed plans

For real work, prepare a [trusted configuration and reviewed task plan](ORCHESTRATOR.md).
Use a separate directory per repository and mode. This example uses a
different port so the demo can stay open.

```sh
./agents/mission --port 8766 --repo "$PWD" --root "$HOME/scion-live-runs" \
  --config /path/to/approved-config.json --plan /path/to/reviewed-plan.json --jobs 2
```

The server loads one plan and configuration at startup. The browser can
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
