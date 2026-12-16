"""Offline scheduler tests, including actual Git integration and approval."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mission import Missions
from orchestrator import Orchestrator
from scheduler import classify, dispatch_order, route, validate_scheduler
from scion_agents import Pool
from test_orchestrator import git, script, task


def profile(tier=1):
    return {"kinds": ["code", "docs"], "tier": tier, "slots": 1}


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.org")
        git(self.repo, "commit", "-qm", "init", "--allow-empty")
        self.config = {
            "workers": {
                name: dict(script(f"open('{name}','w').write('{name}')"), model=name)
                for name in ("a", "b")
            },
            "scheduler": {"a": profile(), "b": profile(2)},
            "checks": [[sys.executable, "-c", "pass"]],
        }

    def test_scopes_and_depth(self):
        self.assertEqual(classify(dict(task("a"), paths=["README.md"])), "docs")
        self.assertEqual(
            classify(dict(task("a"), paths=["agents/test_agents.py"])), "tests"
        )
        self.assertEqual(classify(dict(task("a"), title="fix deadlock")), "complex")
        self.assertEqual(
            classify(dict(task("a"), paths=["README.md", "lib.rs"])), "code"
        )
        plan = [task("a"), task("b"), task("c", ["b"])]
        self.assertEqual(
            [t["id"] for t in dispatch_order(plan, self.config)], ["b", "a", "c"]
        )
        self.assertEqual(route(plan, {}), (plan, {}))

    def test_availability_and_capacity(self):
        self.config["workers"]["a"]["argv"][0] = "/missing/worker"
        self.assertEqual(route([task("a")], self.config)[0][0]["worker"], "b")
        self.config["scheduler"]["b"]["enabled"] = False
        with self.assertRaisesRegex(ValueError, "No available"):
            route([task("a")], self.config)
        self.config["workers"]["b"]["model"] = "a"
        self.config["scheduler"]["b"]["slots"] = 2
        with self.assertRaisesRegex(ValueError, "capacity"):
            validate_scheduler(self.config)

    def test_missing_model_in_recent_catalog(self):
        self.config["workers"]["a"] = {"driver": "codex", "model": "unlisted"}
        with patch("scheduler.codex_catalog", return_value={"listed"}):
            self.assertEqual(route([task("a")], self.config)[0][0]["worker"], "b")

    def test_disabled_after_approval(self):
        self.config["scheduler"]["a"]["enabled"] = False
        runner = Orchestrator(Pool(self.repo, self.base / "run"), self.config, 2, 10)
        with self.assertRaisesRegex(ValueError, "Approved worker unavailable"):
            runner.execute([task("a")], "HEAD", "disabled")
        self.assertFalse(git(self.repo, "branch", "--list", "agents/disabled"))

    def test_shared_slots_in_execution(self):
        self.config["workers"]["b"].update(
            script("assert open('a').read()=='a'; open('b','w').write('b')"), model="a"
        )
        runner = Orchestrator(Pool(self.repo, self.base / "run"), self.config, 2, 10)
        status = runner.execute([task("a"), task("b")], "HEAD", "slots")
        self.assertEqual(status["tasks"]["b"]["base"], status["tasks"]["a"]["commit"])

    def test_approval_is_pinned(self):
        cfg = self.config
        cfg["planner"] = script("print(" + repr(json.dumps([task("b")])) + ")")
        cfg["workers"]["a"].update(script("open('b','w').write('selected')"))
        m = Missions(self.base / "live", self.repo, cfg)
        self.addCleanup(m.lock.close)
        token = m.propose("schedule")["draft"]
        with m.cond:
            self.assertTrue(m.cond.wait_for(lambda: m.draft["state"] != "planning", 10))
        self.assertEqual(m.draft["state"], "ready", m.draft)
        self.assertEqual(m.plan[0]["worker"], "a")
        self.assertEqual(m.draft["routing"]["b"]["suggested"], "b")
        with patch(
            "scheduler.route", side_effect=AssertionError("unexpected rerouting")
        ):
            key = m.action("start", None, token)["id"]
            with m.cond:
                self.assertTrue(m.cond.wait_for(lambda: m.current is None, 20))
        status = m.state(key)["run"]
        self.assertEqual(status["state"], "complete", status)
        self.assertEqual(git(self.repo, "show", f"agents/{key}:b"), "selected")
        self.assertEqual(status["tasks"]["b"]["routing"]["model"], "a")
        self.assertEqual(m.simulate(key)["routing"]["b"]["samples"], 1)
        self.assertEqual(m.runs(), [key])

    def test_failures_and_costs(self):
        def sample(model, success, usd):
            return {
                "state": "tested" if success else "failed",
                "worker_seconds": 10,
                "routing": {"kind": "code", "driver": "command", "model": model},
                "usage": {"cost_usd": usd},
            }

        def choose(rows):
            (self.base / ".run.json").write_text(
                json.dumps({"state": "complete", "tasks": dict(enumerate(rows))})
            )
            return route([task("a")], self.config, [self.base])[1]["a"]

        self.assertEqual(choose([])["worker"], "a")
        self.assertEqual(choose([sample("a", False, 0)] * 3)["worker"], "b")
        rows = [sample("a", True, 4), sample("b", True, 1)] * 3
        self.assertEqual(choose(rows)["worker"], "b")
        self.assertEqual(choose(rows)["cost_basis"], "usd")
        self.assertEqual(choose(rows[:-1])["cost_basis"], "tier")
        self.assertEqual(choose([{"state": "tested"}])["samples"], 0)
