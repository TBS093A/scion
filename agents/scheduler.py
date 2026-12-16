"""Deterministic routing before approval and capacity checks at dispatch."""

import json
import math
import os
import re
import shutil
import time
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

KINDS = {"docs", "tests", "code", "complex"}


def classify(task):
    paths = [Path(p.lower()) for p in task["paths"]]
    if all(p.suffix in {".md", ".rst", ".adoc"} for p in paths):
        return "docs"
    if (
        len(paths) >= 4
        or len(task.get("depends_on", [])) >= 3
        or re.search(
            r"\b(concurrency|deadlock|race condition|cryptography|authentication|migration|unsafe|współbieżność|migracja)\b",
            task["title"],
            re.IGNORECASE,
        )
    ):
        return "complex"
    if all(
        "tests" in p.parts
        or p.name.startswith("test_")
        or p.stem.endswith(("_test", ".test", ".spec"))
        for p in paths
    ):
        return "tests"
    return "code"


def priorities(plan):
    depth = {t["id"]: 1 for t in plan}
    for t in reversed(plan):
        for parent in t.get("depends_on", []):
            depth[parent] = max(depth[parent], depth[t["id"]] + 1)
    return depth


def codex_catalog():
    """A recent local CLI catalog can rule out missing models, not predict quota."""
    cache = (
        Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        / "models_cache.json"
    )
    try:
        if not 0 <= time.time() - cache.stat().st_mtime < 86400:
            return set()
        return {
            entry["slug"]
            for entry in json.loads(cache.read_text())["models"]
            if entry.get("visibility") == "list"
        }
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return set()


def available(spec):
    driver = spec["driver"]
    if driver == "command":
        return bool(shutil.which(spec["argv"][0]))
    if driver == "claude":
        return bool(
            shutil.which(str(Path.home() / ".local/bin/claude"))
            or shutil.which("claude")
        )
    if driver == "codex" and spec.get("model"):
        catalog = codex_catalog()
        if catalog and spec["model"] not in catalog:
            return False
    return driver in ("codex", "local") and bool(shutil.which("codex"))


def resource(spec):
    return (spec["driver"], spec.get("model", "default"))


def validate_scheduler(config):
    if "scheduler" not in config:
        return
    profiles = config["scheduler"]
    if not isinstance(profiles, dict) or set(profiles) != set(config["workers"]):
        raise ValueError("Each worker needs a scheduler profile")
    slots = {}
    for name, p in profiles.items():
        if (
            not isinstance(p, dict)
            or set(p) - {"kinds", "tier", "slots", "enabled"}
            or not isinstance(p.get("kinds"), list)
            or not p["kinds"]
            or set(p["kinds"]) - KINDS
            or type(p.get("tier")) is not int
            or not 1 <= p["tier"] <= 3
            or type(p.get("slots")) is not int
            or not 1 <= p["slots"] <= 8
            or type(p.get("enabled", True)) is not bool
        ):
            raise ValueError(f"Invalid scheduler profile: {name}")
        spec = config["workers"][name]
        if not isinstance(spec.get("model"), str) or not spec["model"].strip():
            raise ValueError(f"Scheduled workers require an explicit model: {name}")
        key = resource(spec)
        if slots.setdefault(key, p["slots"]) != p["slots"]:
            raise ValueError("Profiles sharing a model must share the same capacity")


def history(roots):
    """Only take measurements from terminal tasks with a known model."""
    samples = defaultdict(list)
    for root in roots[:30]:
        try:
            status = json.loads((root / ".run.json").read_text())
            if status["state"] not in ("complete", "failed", "stopped"):
                continue
            for t in status["tasks"].values():
                if t["state"] not in ("tested", "failed"):
                    continue
                route = t.get("routing", {})
                if not route.get("model") or route.get("model") == "default":
                    continue
                seconds = t.get("worker_seconds")
                cost = t.get("usage", {}).get("cost_usd")
                if not all(
                    v is None
                    or (type(v) in (float, int) and math.isfinite(v) and v >= 0)
                    for v in (seconds, cost)
                ):
                    continue
                key = (route["kind"], route["driver"], route["model"])
                samples[key].append((t["state"] == "tested", seconds, cost))
        except (
            ValueError,
            TypeError,
            KeyError,
            OSError,
            AttributeError,
            OverflowError,
        ):
            continue
    return samples


def measures(rows):
    n = len(rows)
    failures = sum(not row[0] for row in rows)
    times = [row[1] for row in rows if row[0] and row[1] is not None]
    costs = [row[2] for row in rows if row[0] and row[2] is not None]
    return {
        "samples": n,
        "failures": failures,
        "seconds": median(times) if times else None,
        "usd": median(costs) if len(costs) >= 3 else None,
    }


def route(plan, config, roots=()):
    if "scheduler" not in config:
        return plan, {}
    validate_scheduler(config)
    stats = history(roots)
    workers = config["workers"]
    profiles = config["scheduler"]
    ready = {
        name
        for name, p in profiles.items()
        if p.get("enabled", True) and available(workers[name])
    }
    result = []
    report = {}
    for task in plan:
        kind = classify(task)
        candidates = {}
        for name, p in profiles.items():
            if name not in ready or kind not in p["kinds"]:
                continue
            driver, model = resource(workers[name])
            candidates[name] = {
                "kind": kind,
                "driver": driver,
                "model": model,
                "tier": p["tier"],
                **measures(stats.get((kind, driver, model), ())),
            }
        if not candidates:
            raise ValueError(f"No available worker for {kind}: {task['id']}")
        measured = all(v["usd"] is not None for v in candidates.values())
        maximum = (
            max((v["usd"] for v in candidates.values()), default=0)
            if measured
            else None
        )
        for name, v in candidates.items():
            price = (v["usd"] / (maximum or 1)) if measured else (v["tier"] - 1) / 2
            penalty = v["failures"] / (v["samples"] + 2)
            latency = min(v["seconds"] or 0, 600) / 600 if v["samples"] >= 3 else 0
            v["score"] = round(
                50 * penalty + 20 * price + 10 * latency + int(name != task["worker"]),
                3,
            )
        best = min(candidates, key=lambda name: (candidates[name]["score"], name))
        result.append(dict(task, worker=best))
        report[task["id"]] = {
            **candidates[best],
            "worker": best,
            "suggested": task["worker"],
            "cost_basis": "usd" if measured else "tier",
            "choices": len(candidates),
            "alternatives": {
                n: {"model": v["model"], "score": v["score"]}
                for n, v in candidates.items()
                if n != best
            },
        }
    return result, report


def dispatch_order(plan, config):
    if "scheduler" not in config:
        return plan
    depth = priorities(plan)
    return sorted(plan, key=lambda t: -depth[t["id"]])


def free_slot(task, wave, records, config):
    if "scheduler" not in config:
        return True
    name = task["worker"]
    profile = config["scheduler"][name]
    workers = config["workers"]
    key = resource(workers[name])
    used = Counter(resource(workers[records[k]["worker"]]) for k in wave)
    return used[key] < profile["slots"]
