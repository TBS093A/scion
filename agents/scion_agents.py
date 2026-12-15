"""Local multi-agent workspaces. Run as a stdio MCP server."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from coordinator import Coordinator, register
from mcp.server.fastmcp import FastMCP


def run(*args, cwd, env=None, data=None):
    child = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    child.update(env or {})
    if args[0] == "git":
        child = {k: v for k, v in child.items() if not k.startswith("SCION_")}
        args = ("git", "-c", "core.hooksPath=/dev/null", *args[1:])
    result = subprocess.run(
        args,
        check=False,
        cwd=cwd,
        env=child,
        input=data or b"",
        capture_output=True,
        timeout=120,
    )
    if result.returncode:
        # Keep credentials and arbitrary command output out of the model context.
        raise RuntimeError(f"{args[0]} failed (exit {result.returncode})")
    return result.stdout


def valid(name):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}", name):
        raise ValueError("Use a short alphanumeric workspace name with - or _")
    return name


def native(path, *args):
    out = json.loads(run("scion", "--json", *args, cwd=path))
    if out["schema"] != f"scion.cli.{args[0]}.v1":
        raise ValueError("Unexpected Scion CLI schema")
    return out["data"]


class Pool:
    def __init__(self, repo, root):
        self.repo = Path(repo).resolve(strict=True)
        self.root = Path(root).resolve()
        self.coordinator = Coordinator(self)
        if self.root.is_relative_to(self.repo):
            raise ValueError("Choose a workspace root outside the source repository")
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        with self.lock():
            marker = self.root / ".source"
            if not marker.exists():
                if any(p.name != ".lock" for p in self.root.iterdir()):
                    raise ValueError("Use an empty workspace root")
                marker.write_text(str(self.repo))
            if marker.read_text() != str(self.repo):
                raise ValueError("Workspace root belongs to another repository")

    @contextmanager
    def lock(self):
        with (self.root / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def info(self, name):
        path = self.root / valid(name)
        if path.is_symlink() or (path / "work").is_symlink():
            raise ValueError("Invalid workspace path")
        record = json.loads((path / "meta.json").read_text())
        return {**record, "name": name, "path": str(path / "work")}

    def names(self):
        return sorted(
            p.name
            for p in self.root.iterdir()
            if not p.is_symlink() and (p / "meta.json").is_file()
        )

    def create(self, name, task, backend, revision):
        path = self.root / valid(name)
        work = path / "work"
        if backend not in ("git", "scion") or not task.strip() or len(task) > 500:
            raise ValueError("Provide a backend and a short task description")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/-]{0,200}", revision):
            raise ValueError("Expected a branch name or commit ID")
        with self.lock():
            if path.exists():
                raise ValueError("Workspace name already in use")
            if backend == "git":
                base = (
                    run(
                        "git",
                        "rev-parse",
                        "--verify",
                        "--end-of-options",
                        revision + "^{commit}",
                        cwd=self.repo,
                    )
                    .decode()
                    .strip()
                )
            path.mkdir(mode=0o700)
            try:
                if backend == "git":
                    run("git", "worktree", "add", "--detach", work, base, cwd=self.repo)
                else:
                    native(path, "checkout", revision, str(work))
                    base = native(work, "status")["base"]
                    # Snapshot the freshly checked out files, never Scion metadata.
                    run("git", "init", "--bare", "snapshot", cwd=path)
                    snapshot = self.snapshot(work, None)
                record = {"task": task, "backend": backend, "base": base}
                if backend == "scion":
                    record["tree"] = snapshot
                tmp = path / ".new"
                tmp.write_text(json.dumps(record))
                tmp.rename(path / "meta.json")
            except Exception:
                # Preserve partial checkouts for manual inspection.
                if not any(path.iterdir()):
                    path.rmdir()
                raise
            return self.info(name)

    def paths(self, work, record):
        if record["backend"] == "git":
            if run("git", "ls-files", "-u", cwd=work):
                raise ValueError("Resolve conflicts first")
            tracked = run(
                "git",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--name-only",
                "-z",
                record["base"],
                "--",
                cwd=work,
            )
            other = run(
                "git", "ls-files", "--others", "--exclude-standard", "-z", cwd=work
            )
            paths = {os.fsdecode(p) for p in (tracked + other).split(b"\0") if p}
        else:
            status = native(work, "status")
            if (
                status["base"] != record["base"]
                or status["conflicts"]
                or status["redacted_dirty"]
            ):
                raise ValueError(
                    "Use the original Scion base and resolve conflicts first"
                )
            paths = {
                p
                for key in ("added", "modified", "deleted", "mode_changed")
                for p in status[key]
            }
        if any(
            part.lower() in (".git", ".scion", "..")
            for f in paths
            for part in Path(f).parts
        ):
            raise ValueError("Cannot transfer repository metadata")
        return sorted(paths)

    def snapshot(self, work, record, paths=None):
        """Temporary index keeps the agent's real staging area untouched."""
        with tempfile.TemporaryDirectory(dir=work.parent) as temp:
            env = {"GIT_INDEX_FILE": str(Path(temp) / "index")}
            if record is None or record["backend"] == "scion":
                env.update(
                    GIT_DIR=str(work.parent / "snapshot"), GIT_WORK_TREE=str(work)
                )

            def git(*args, data=None):
                return run("git", *args, cwd=work, env=env, data=data)

            if record is None:
                git("add", "-f", "--", ".", ":(exclude,top,icase).scion")
            else:
                git("read-tree", record.get("tree", record["base"]))
                git(
                    "--literal-pathspecs",
                    "add",
                    "-f",
                    "-A",
                    "--pathspec-from-file=-",
                    "--pathspec-file-nul",
                    data=b"\0".join(os.fsencode(p) for p in paths),
                )
            return git("write-tree").decode().strip()

    def changes(self, name, patch=False):
        record = self.info(name)
        work = Path(record["path"])
        if not work.is_dir():
            raise ValueError("Missing working directory")
        paths = self.paths(work, record)
        if not patch:
            return paths
        if not paths:
            raise ValueError("No changes to export")
        tree = self.snapshot(work, record, paths)
        env = {}
        if record["backend"] == "scion":
            env = {"GIT_DIR": str(work.parent / "snapshot"), "GIT_WORK_TREE": str(work)}
        args = [
            "git",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--src-prefix=a/",
            "--dst-prefix=b/",
        ]
        base = record.get("tree", record["base"])
        paths = run(*args, "--name-only", "-z", base, tree, "--", cwd=work, env=env)
        files = [os.fsdecode(p) for p in paths.split(b"\0") if p]
        if any(
            part.lower() in (".git", ".scion") for f in files for part in Path(f).parts
        ):
            raise ValueError("Cannot transfer repository metadata")
        if not files:
            raise ValueError("No changes to export")
        data = run(
            *args, "--binary", "--full-index", base, tree, "--", cwd=work, env=env
        )
        return files, data

    def report(self):
        with self.lock():
            owners, items = {}, []
            for name in self.names():
                try:
                    files = self.changes(name)
                    items.append({**self.info(name), "files": files})
                    for file in files:
                        owners.setdefault(file, []).append(name)
                except (
                    ValueError,
                    RuntimeError,
                    OSError,
                    subprocess.TimeoutExpired,
                ) as e:
                    items.append({"name": name, "error": str(e)})
            return {
                "workspaces": items,
                "scope_warnings": self.coordinator.warnings_locked(items),
                "overlaps": {f: ns for f, ns in owners.items() if len(ns) > 1},
            }

    def bridge(self, source, target=None, digest=None):
        with self.lock():
            files, data = self.changes(source, patch=True)
            sha = hashlib.sha256(data).hexdigest()
            if digest is not None and (not target or digest != sha):
                raise ValueError("Patch changed or target missing. Preview again.")
            artifact = self.root / source / (sha + ".patch")
            if artifact.is_symlink() or (
                artifact.exists() and artifact.read_bytes() != data
            ):
                raise ValueError("Stored patch does not match preview")
            if not artifact.exists():
                with artifact.open("xb") as out:
                    out.write(data)
            result = {
                "files": files,
                "sha256": sha,
                "patch": str(artifact),
                "applied": False,
            }
            if target is not None:
                if target == source or self.changes(target):
                    raise ValueError("Choose a different, clean target")
                dest = self.info(target)
                work = Path(dest["path"])
                if dest["backend"] == "git" and run(
                    "git", "status", "--porcelain", "-z", cwd=work
                ):
                    raise ValueError("Target has local or staged changes")
                # Run outside any enclosing repository, even for native Scion.
                args = ["git", "apply", "--whitespace=nowarn"]
                env = {"GIT_CEILING_DIRECTORIES": str(work.parent)}
                run(*args, "--check", cwd=work, data=data, env=env)
                result.update(target=target, applicable=True)
                if digest is not None:
                    run(*args, cwd=work, data=data, env=env)
                    result["applied"] = True
            return result


def server(pool):
    mcp = FastMCP("scion-agents")

    @mcp.tool()
    def workspace_create(
        name: str,
        task: str,
        backend: Literal["git", "scion"] = "git",
        revision: str = "main",
    ) -> dict[str, Any]:
        """Create a detached Git worktree or native Scion checkout. Edit files at path."""
        return pool.create(name, task, backend, revision)

    @mcp.tool()
    def workspace_list() -> dict[str, Any]:
        """Show edits, same-file overlaps and task reservation warnings."""
        return pool.report()

    @mcp.tool()
    def patch_preview(source: str, target: str | None = None) -> dict[str, Any]:
        """Export a local binary Git patch. If target is given, check clean applicability."""
        return pool.bridge(source, target)

    @mcp.tool()
    def patch_apply(source: str, target: str, sha256: str) -> dict[str, Any]:
        """Apply a reviewed patch to a clean managed target. Does not commit or push."""
        return pool.bridge(source, target, sha256)

    @mcp.tool()
    def run_status() -> dict[str, Any]:
        """Read progress, checks and provider-reported usage for this orchestration root."""
        path = pool.root / ".run.json"
        return json.loads(path.read_text()) if path.exists() else {"state": "idle"}

    register(mcp, pool.coordinator)
    return mcp


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    server(Pool(args.repo, args.root)).run(transport="stdio")
