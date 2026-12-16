"""Offline dashboard tests, including the HTTP and orchestration boundaries."""

import json
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from mission import Handler, Missions, load_projects
from scion_agents import run


class MissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.m = Missions(Path(tmp.name))
        self.addCleanup(self.m.lock.close)
        self.m.plan = self.m.plan[:1]
        self.m.config["workers"]["Backend"]["argv"] = [
            sys.executable,
            "-c",
            "open('order.py','w').write('class Order:\\n    express=False\\n    def __init__(self, amount): pass\\n')",
        ]

    def wait(self):
        with self.m.cond:
            self.assertTrue(
                self.m.cond.wait_for(lambda: self.m.current is None, timeout=20)
            )

    def test_goals_pin_revision_and_require_one_time_approval(self):
        config = self.m.config
        config["planner"] = {
            "driver": "command",
            "argv": [
                sys.executable,
                "-c",
                "import sys; assert 'model change' in sys.stdin.read();print("
                + repr(json.dumps(self.m.plan))
                + ")",
            ],
        }
        m = Missions(self.m.base / "live", self.m.repo, config)
        self.addCleanup(m.lock.close)
        self.m = m
        with self.assertRaises(ValueError):
            m.propose(" ")
        with self.assertRaises(ValueError):
            m.action("start", None)
        for index in range(2):
            token = m.propose("model change")["draft"]
            with m.cond:
                self.assertTrue(
                    m.cond.wait_for(lambda: m.draft["state"] != "planning", timeout=10)
                )
            self.assertEqual(m.state("draft")["draft"]["state"], "ready")
            self.assertFalse(m.runs())
            if index == 0:
                original = token
        with self.assertRaises(ValueError):
            m.action("start", None, original)
        before = m.draft["base"]
        run("git", "commit", "--allow-empty", "-m", "later", cwd=m.repo)
        key = m.action("start", None, token)["id"]
        self.wait()
        report = m.state(key)["run"]
        self.assertEqual(report["base"], before)
        self.assertEqual(report["state"], "complete")
        with self.assertRaises(ValueError):
            m.action("start", None, token)

    def test_recover_requires_new_approval(self):
        plan = self.m.plan
        config = self.m.config
        config["planner"] = {"driver": "codex"}
        gate = self.m.base / "allow"
        config["checks"] = [
            [
                sys.executable,
                "-c",
                f"from pathlib import Path; assert Path({str(gate)!r}).exists()",
            ]
        ]
        m = Missions(self.m.base / "live", self.m.repo, config)
        self.m = m
        self.addCleanup(m.lock.close)
        m.plan = plan
        m.draft = {
            "state": "ready",
            "id": "old",
            "goal": "demo",
            "usage": {},
            "base": "HEAD",
        }
        key = m.action("start", None, "old")["id"]
        self.wait()
        self.assertEqual(m.state(key)["run"]["state"], "failed")
        token = m.action("recover", key)["draft"]
        self.assertIsNone(m.current)
        with self.assertRaises(ValueError):
            m.action("start", None, "old")
        gate.touch()
        new = m.action("start", None, token)["id"]
        self.wait()
        status = m.state(new)["run"]
        self.assertEqual(status["state"], "complete")
        self.assertEqual(status["resumed_from"], key)

    def test_project_memory_end_to_end(self):
        plan = self.m.plan
        config = self.m.config
        check = "import sys; s=sys.stdin.read(); assert 'sample note' in s and 'untrusted JSON' in s;"
        config["planner"] = {
            "driver": "command",
            "argv": [
                sys.executable,
                "-c",
                check + "print(" + repr(json.dumps(plan)) + ")",
            ],
        }
        config["workers"]["Backend"]["argv"][-1] = (
            check + config["workers"]["Backend"]["argv"][-1]
        )
        repo = self.m.repo
        base = self.m.base / "memory"
        original = Missions(base, repo, config)
        try:
            key = original.remember(
                {"action": "remember", "kind": "decision", "text": "sample note"}
            )["note"]
        finally:
            original.lock.close()
        m = Missions(base, repo, config)
        self.m = m
        self.addCleanup(m.lock.close)
        self.assertEqual(m.state("")["memory"][0]["id"], key)
        with self.assertRaises(ValueError):
            m.propose("test goal", [])
        draft = m.propose("test goal", [key])["draft"]
        with m.cond:
            self.assertTrue(
                m.cond.wait_for(lambda: m.draft["state"] != "planning", timeout=10)
            )
        self.assertEqual(m.draft["state"], "ready")
        with self.assertRaises(ValueError):
            m.remember({"action": "forget", "note": key})
        run_id = m.action("start", None, draft)["id"]
        self.wait()
        report = m.state(run_id)["run"]
        self.assertEqual(report["state"], "complete")
        self.assertEqual(report["memory_ids"], [key])
        self.assertNotIn("sample note", json.dumps(report))
        m.remember(
            {"action": "remember", "kind": "lesson", "text": "next", "source": run_id}
        )
        m.remember({"action": "forget", "note": key})
        self.assertEqual([n["text"] for n in m.state("")["memory"]], ["next"])
        self.assertNotIn("sample note", m.memory.path.read_text())

    def test_memory_boundaries(self):
        with self.assertRaises(ValueError):
            self.m.remember({"action": "remember", "kind": "decision", "text": "bad"})
        cfg = dict(self.m.config, planner={"driver": "command"})
        m = Missions(self.m.base / "memory", self.m.repo, cfg)
        self.addCleanup(m.lock.close)
        note = {"action": "remember", "kind": "lesson", "text": "first"}
        for change in (
            {"source": "../a"},
            {"text": " "},
            {"text": "x" * 351},
            {"kind": "instruction"},
        ):
            with self.assertRaises(ValueError):
                m.remember(dict(note, **change))
        m.remember(note)
        with self.assertRaises(ValueError):
            m.remember(note)
        for i in range(11):
            m.remember(dict(note, text=str(i)))
        with self.assertRaises(ValueError):
            m.remember(dict(note, text="overflow"))
        self.assertEqual(m.memory.path.stat().st_mode & 0o777, 0o600)
        m.draft = {"state": "ready", "id": "a"}
        with self.assertRaises(ValueError):
            m.action("discard", None, "wrong")
        m.action("discard", None, "a")
        self.assertFalse(m.draft)

    def test_demo_rejects_goals(self):
        with self.assertRaises(ValueError):
            self.m.propose("Do something")

    def test_graph_patch_and_history(self):
        key = self.m.action("start", None)["id"]
        self.wait()
        state = self.m.state(key)
        self.assertEqual(state["run"]["state"], "complete", state)
        self.assertEqual(state["run"]["tasks"]["model"]["checks_passed"], 2)
        self.assertIn("+class Order", self.m.patch(key, "model")["text"])
        self.assertEqual(self.m.runs(), [key])
        with self.assertRaises(ValueError):
            self.m.patch(key, "../model")
        with self.assertRaises(ValueError):
            self.m.state("../other")

    def test_stop_during_pause(self):
        entered = threading.Event()
        release = threading.Event()
        original = self.m.checkpoint

        def block():
            entered.set()
            release.wait(5)
            original()

        with patch.object(self.m, "checkpoint", block):
            key = self.m.action("start", None)["id"]
            self.assertTrue(entered.wait(5))
            with self.assertRaises(ValueError):
                self.m.action("start", None)
            with self.assertRaises(ValueError):
                self.m.action("stop", "stale")
            self.m.action("pause", key)
            release.set()
            deadline = time.monotonic() + 5
            while (
                self.m.state(key)["control"] != "paused" and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            self.assertEqual(self.m.state(key)["control"], "paused")
            self.m.action("stop", key)
            self.wait()
        self.assertEqual(self.m.state(key)["run"]["state"], "stopped")
        self.assertFalse(run("git", "branch", "--list", "agents/*", cwd=self.m.repo))

    def test_project_history_isolation(self):
        base = self.m.base
        cfg = base / "config.json"
        cfg.write_text(json.dumps(dict(self.m.config, planner={"driver": "codex"})))
        manifest = base / "registry.json"
        for name in ("alpha", "beta"):
            run("git", "init", name, cwd=base)
        manifest.write_text(
            json.dumps(
                {name: {"repo": name, "config": cfg.name} for name in ("alpha", "beta")}
            )
        )
        projects = load_projects(manifest, base / "runs", 1)
        for obj in projects.values():
            self.addCleanup(obj.lock.close)
        projects["alpha"].remember(
            {"action": "remember", "kind": "lesson", "text": "alpha only"}
        )
        self.assertEqual(projects["beta"].state("")["memory"], [])
        self.assertNotEqual(projects["alpha"].base, projects["beta"].base)
        self.assertEqual(projects["beta"].state("")["repo"], "beta")

    def test_http_boundaries(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.missions = self.m
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:

                def request(method, path, headers):
                    client = HTTPConnection(*server.server_address, timeout=3)
                    client.request(
                        method,
                        path,
                        body=json.dumps({"action": "start"}),
                        headers=headers,
                    )
                    response = client.getresponse()
                    response.read()
                    client.close()
                    return response.status

                self.assertEqual(request("GET", "/state", {}), 200)
                server.clients = {"192.0.2.1"}
                self.assertEqual(request("GET", "/state", {}), 403)
                server.clients = {"127.0.0.1"}
                self.assertEqual(
                    request("GET", "/state", {"Host": "other.invalid"}), 403
                )
                self.assertEqual(request("GET", "/../mission.py", {}), 404)
                self.assertEqual(request("POST", "/control", {}), 403)
                self.assertEqual(
                    request(
                        "POST",
                        "/control",
                        {"Origin": "https://other.invalid", "X-Scion": "control"},
                    ),
                    403,
                )
                server.projects = {"alpha": self.m}
                self.assertEqual(
                    request("GET", "/state", {"X-Scion-Project": "alpha"}), 200
                )
                self.assertEqual(
                    request("GET", "/state", {"X-Scion-Project": "../cart"}), 404
                )
                headers = {
                    "Origin": f"http://127.0.0.1:{server.server_port}",
                    "X-Scion": "control",
                }
                self.assertEqual(request("POST", "/control", headers), 409)
                self.assertEqual(self.m.runs(), [])
            finally:
                server.shutdown()
                thread.join()
