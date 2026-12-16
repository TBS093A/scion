"""Resume a verified integration chain into a new workspace pool."""

import fcntl
import hashlib
import json
from pathlib import Path

from scion_agents import run


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def resume_plan(previous, repo, config):
    """Reuse only commits along the recorded, linear, tested chain."""
    root = Path(previous).resolve(strict=True)
    if (root / ".source").read_text() != str(repo.resolve()):
        raise ValueError("Checkpoint belongs to another repository")
    with (root / ".executing").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        status = json.loads((root / ".run.json").read_text())
    plan = json.loads((root / "plan.json").read_text())
    if status["state"] not in ("failed", "stopped", "running"):
        raise ValueError("Only interrupted or failed runs can be resumed")
    if status.get("policy") != fingerprint([config, plan]):
        raise ValueError("Plan or execution configuration does not match checkpoint")

    def commit_id(revision):
        return (
            run(
                "git",
                "rev-parse",
                "--verify",
                "--end-of-options",
                revision + "^{commit}",
                cwd=repo,
            )
            .decode()
            .strip()
        )

    head = status["base"]
    if commit_id(head) != head:
        raise ValueError("Missing base")
    finished = set()
    by_id = {t["id"]: t for t in plan}
    for key in status.get("tested_order", []):
        entry = status["tasks"][key]
        if (
            key in finished
            or entry["state"] != "tested"
            or entry.get("checks_passed") != len(config["checks"])
            or not set(by_id[key].get("depends_on", [])).issubset(finished)
        ):
            raise ValueError("Incomplete checkpoint")
        revision = entry["commit"]
        parents = (
            run(
                "git",
                "show",
                "-s",
                "--format=%P",
                "--end-of-options",
                revision,
                cwd=repo,
            )
            .decode()
            .strip()
        )
        if commit_id(revision) != revision or parents != head:
            raise ValueError("Broken integration chain")
        head = revision
        finished.add(key)
    remaining = [
        dict(t, depends_on=[d for d in t.get("depends_on", []) if d not in finished])
        for t in plan
        if t["id"] not in finished
    ]
    if not remaining:
        raise ValueError(
            "All tasks passed. Inspect the final checkpoint before publication."
        )
    review_base = status.get("review_base", status["base"])
    if commit_id(review_base) != review_base:
        raise ValueError("Missing review base")
    run("git", "merge-base", "--is-ancestor", review_base, head, cwd=repo)
    return remaining, head, review_base
