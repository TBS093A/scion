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

from mission import Handler, Missions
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
                self.assertEqual(self.m.runs(), [])
            finally:
                server.shutdown()
                thread.join()
