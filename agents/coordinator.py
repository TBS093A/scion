"""Single-host task scheduling under the workspace pool's process lock."""

import json
import os
import re
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any, Literal


def scope(paths):
    if not 1 <= len(paths) <= 128:
        raise ValueError("Declare 1 to 128 repository-relative files or directories")
    for path in paths:
        if (
            not path.strip()
            or len(path) > 1024
            or any(c in path for c in "\\\0*?[]")
            or any(
                part.lower() in ("", ".", "..", ".git", ".scion")
                for part in path.split("/")
            )
        ):
            raise ValueError(f"Invalid literal repository path: {path!r}")
    return sorted(set(paths))


def overlaps(left, right):
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def active(task, now):
    return task.get("expires_at", 0) > now


def planned_overlaps(tasks):
    """Group unfinished tasks at the shared file or ancestor directory."""
    owners = {}
    for task in tasks.values():
        if "completed_at" not in task:
            for path in task["paths"]:
                owners.setdefault(path, set()).add(task["id"])
    hits = {p: set(ids) for p, ids in owners.items() if len(ids) > 1}
    for path, ids in owners.items():
        for parent in Path(path).parents:
            others = owners.get(str(parent))
            if others and len(others | ids) > 1:
                hits.setdefault(str(parent), set()).update(others, ids)
    return {p: sorted(ids) for p, ids in sorted(hits.items())}


def view(tasks, key, now, reservations=None):
    task = tasks[key]
    result = {k: v for k, v in task.items() if k != "lease"}
    if "completed_at" in task:
        return dict(result, state="done")
    if active(task, now):
        return dict(result, state="running")
    if "lease" in task:
        result["expired"] = True
        result["previous_workspace"] = result.pop("workspace")
        result["previous_agent"] = result.pop("agent")
    waiting = [dep for dep in task["depends_on"] if "completed_at" not in tasks[dep]]
    conflicts = {}
    if reservations is None:
        reservations = [t for t in tasks.values() if active(t, now)]
    for other in reservations:
        hits = [p for p in task["paths"] if any(overlaps(p, q) for q in other["paths"])]
        if hits:
            conflicts[other["id"]] = hits
    return dict(
        result,
        state="blocked" if waiting or conflicts else "ready",
        waiting_for=waiting,
        conflicts=conflicts,
    )


class Coordinator:
    def __init__(self, pool, clock=time.time):
        self.pool = pool
        self.file = pool.root / ".tasks.json"
        self.clock = clock

    def _load(self):
        if not self.file.exists():
            return {}
        data = json.loads(self.file.read_text())
        if data["version"] != 1:
            raise ValueError("Unsupported task registry version")
        return data["tasks"]

    def _save(self, tasks):
        with tempfile.NamedTemporaryFile(
            mode="w", dir=self.pool.root, delete=False
        ) as f:
            try:
                json.dump({"version": 1, "tasks": tasks}, f)
                f.flush()
                os.fsync(f.fileno())
                os.replace(f.name, self.file)
            finally:
                Path(f.name).unlink(missing_ok=True)

    def create(self, task_id, title, paths, depends_on=None):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}", task_id):
            raise ValueError("Invalid task ID")
        if not title.strip() or len(title) > 500:
            raise ValueError("Provide a short title")
        deps = sorted(set(depends_on or []))
        with self.pool.lock():
            tasks = self._load()
            if task_id in tasks:
                raise ValueError("Task already exists")
            # Edges only point to older tasks, so a cycle cannot be introduced.
            if any(d not in tasks for d in deps):
                raise ValueError("Dependencies must already exist")
            now = self.clock()
            tasks[task_id] = {
                "id": task_id,
                "title": title,
                "paths": scope(paths),
                "depends_on": deps,
                "created_at": now,
            }
            self._save(tasks)
            return view(tasks, task_id, now)

    def board(self):
        with self.pool.lock():
            tasks = self._load()
            now = self.clock()
            reservations = [t for t in tasks.values() if active(t, now)]
            task_views = [view(tasks, k, now, reservations) for k in tasks]
            state_counts = {
                state: 0 for state in ("ready", "blocked", "running", "done")
            }
            for task in task_views:
                state_counts[task["state"]] += 1
            return {
                "tasks": task_views,
                "planned_overlaps": planned_overlaps(tasks),
                "as_of": now,
                "state_counts": state_counts,
            }

    def claim(self, workspace, agent, task_id=None, ttl=900):
        if not agent.strip() or len(agent) > 100 or not 30 <= ttl <= 86400:
            raise ValueError("Provide an agent name and a 30–86400 second lease")
        with self.pool.lock():
            info = self.pool.info(workspace)
            if not Path(info["path"]).is_dir():
                raise ValueError("Workspace checkout is missing")
            tasks = self._load()
            now = self.clock()
            if task_id is not None and task_id not in tasks:
                raise ValueError("Unknown task")
            reservations = [t for t in tasks.values() if active(t, now)]
            for t in reservations:
                if t["workspace"] == workspace:
                    return {"claimed": False, "workspace_busy": t["id"]}
            for key in [task_id] if task_id is not None else tasks:
                candidate = view(tasks, key, now, reservations)
                if candidate["state"] != "ready":
                    if task_id is not None:
                        return {"claimed": False, "task": candidate}
                    continue
                lease = secrets.token_hex(24)
                tasks[key].update(
                    lease=lease, workspace=workspace, agent=agent, expires_at=now + ttl
                )
                self._save(tasks)
                return {
                    "claimed": True,
                    "task": view(tasks, key, now),
                    "lease": lease,
                    "path": info["path"],
                }
            return {"claimed": False, "reason": "No ready tasks"}

    def update(self, task_id, lease, action, ttl=900, note=""):
        with self.pool.lock():
            tasks = self._load()
            task = tasks.get(task_id)
            now = self.clock()
            if not task or not active(task, now) or task["lease"] != lease:
                raise ValueError("Invalid or expired lease")
            if len(note) > 1000:
                raise ValueError("Use at most 1000 characters for the handoff note")
            if action == "renew":
                if not 30 <= ttl <= 86400:
                    raise ValueError("TTL must be 30–86400 seconds")
                task["expires_at"] = now + ttl
            elif action in ("release", "complete"):
                del task["lease"], task["expires_at"]
                task["note"] = note
                if action == "complete":
                    task["completed_at"] = now
                else:
                    del task["agent"], task["workspace"]
            else:
                raise ValueError("Unknown action")
            self._save(tasks)
            return view(tasks, task_id, now)

    def warnings_locked(self, workspaces):
        """Compare real edits with reservations while Pool.report holds its lock."""
        now = self.clock()
        warnings = []
        for t in self._load().values():
            if not active(t, now):
                continue
            for ws in workspaces:
                owner = ws["name"] == t["workspace"]
                for path in ws.get("files", []):
                    covered = any(
                        path == p or path.startswith(p + "/") for p in t["paths"]
                    )
                    if (owner and not covered) or (
                        not owner and any(overlaps(path, p) for p in t["paths"])
                    ):
                        warnings.append(
                            {
                                "task": t["id"],
                                "workspace": ws["name"],
                                "path": path,
                                "kind": "outside_scope"
                                if owner
                                else "reserved_elsewhere",
                            }
                        )
        return warnings


def register(mcp, coordinator):
    @mcp.tool()
    def task_create(
        task_id: str, title: str, paths: list[str], depends_on: list[str] | None = None
    ) -> dict[str, Any]:
        """Queue a task with literal repo paths and optional existing prerequisite IDs."""
        return coordinator.create(task_id, title, paths, depends_on)

    @mcp.tool()
    def task_list() -> dict[str, Any]:
        """Show unmet dependencies, planned path overlaps and active conflicts."""
        return coordinator.board()

    @mcp.tool()
    def task_claim(
        workspace: str, agent: str, task_id: str | None = None, ttl: int = 900
    ) -> dict[str, Any]:
        """Reserve a task or the oldest ready task. Keep the lease for task_update."""
        return coordinator.claim(workspace, agent, task_id, ttl)

    @mcp.tool()
    def task_update(
        task_id: str,
        lease: str,
        action: Literal["renew", "release", "complete"],
        ttl: int = 900,
        note: str = "",
    ) -> dict[str, Any]:
        """Renew for ttl seconds, release to the queue or complete with a handoff note."""
        return coordinator.update(task_id, lease, action, ttl, note)
