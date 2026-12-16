"""Offline orchestration tests with real subprocesses and temporary Git repositories."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from orchestrator import Orchestrator, plan_goal, validate
from recovery import resume_plan
from scion_agents import Pool
from symbols import compare


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo).decode().strip()


def script(source):
    return {"driver": "command", "argv": [sys.executable, "-c", source]}


def task(key, deps=None):
    return {
        "id": key,
        "title": "edit " + key,
        "worker": key,
        "paths": [key],
        "depends_on": deps or [],
    }


class RunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "test@example.org")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "commit", "-qm", "initial", "--allow-empty")
        self.head = git(self.repo, "rev-parse", "HEAD")
        self.pool = Pool(self.repo, self.base / "run")
        self.config = {
            "workers": {"a": script("open('a','w').write('a')")},
            "checks": [[sys.executable, "-c", "assert open('a').read() == 'a'"]],
        }
        self.runner = Orchestrator(self.pool, self.config, 2, 10)

    def test_symbols(self):
        def commit(source):
            for name, text in source.items():
                (self.repo / name).write_text(text)
            git(self.repo, "add", ".")
            git(self.repo, "commit", "-qm", "fixture")
            return git(self.repo, "rev-parse", "HEAD")

        old = commit(
            {
                "a.py": "class A:\n def f(self): return 1\n def g(self): pass\n",
                "b.rs": "fn gone() {}",
            }
        )
        new = commit(
            {
                "a.py": "class A:\n def f(self): return 2\n def g(self): pass\n",
                "b.rs": "impl T { fn now() {} }",
                "bad.rs": "fn (",
            }
        )
        self.assertEqual(
            compare(self.repo, old, new, ["a.py", "b.rs", "bad.rs", "x.txt"]),
            {
                "a.py": {"A.f": "modified"},
                "b.rs": {"gone": "removed", "T::now": "added"},
                "bad.rs": None,
            },
        )

    def test_usage_gate_preserves_tested_prefix(self):
        self.config["limits"] = {"tokens": 10}
        self.config["workers"]["a"] = script("""open('a','w').write('a')
print('{"usage":{"input_tokens":8,"cached_input_tokens":7,"output_tokens":2}}')""")
        self.config["workers"]["b"] = script("open('b','w').write('b')")
        with self.assertRaisesRegex(RuntimeError, "tokens limit"):
            self.runner.execute([task("a"), task("b", ["a"])], "HEAD", "limited")
        self.assertEqual(self.runner.status["tested_order"], ["a"])
        self.assertNotIn("b", self.pool.names())

    def test_missing_cost_blocks_review(self):
        self.config.update(
            limits={"cost_usd": 1}, reviewer=script("raise AssertionError")
        )
        with self.assertRaisesRegex(RuntimeError, "did not report cost"):
            self.runner.execute([task("a")], "HEAD", "unpriced")
        self.assertNotIn("verify-review", self.pool.names())

    def test_cleanup_verifiers_only(self):
        self.config.update(
            cleanup_verified=True,
            reviewer=script("""print('{"approved":true,"findings":[]}')"""),
        )
        result = self.runner.execute([task("a")], "HEAD", "clean")
        self.assertEqual(self.pool.names(), ["a"])
        self.assertEqual(
            result["cleanup"], {"verify-0": "removed", "verify-review": "removed"}
        )
        self.assertEqual(git(self.repo, "show", "agents/clean:a"), "a")

    def test_cleanup_keeps_extra_files(self):
        self.config["cleanup_verified"] = True
        self.config["checks"].append(
            [sys.executable, "-c", "open('artifact','w').write('keep')"]
        )
        result = self.runner.execute([task("a")], "HEAD", "keep")
        self.assertEqual(result["cleanup"]["verify-0"], "retained")
        self.assertTrue((self.pool.root / "verify-0/work/artifact").exists())

    def test_review_gate(self):
        for i, (answer, edit) in enumerate(
            [
                ('{"approved": false, "findings":["a:1"]}', ""),
                ('{"approved": true, "findings":["a:1"]}', ""),
                ('{"approved": "yes", "findings":[]}', ""),
                ('{"approved": true, "findings":[]}', "open('a','w').write('x')"),
                ('{"approved": true, "findings":[]}', ""),
            ]
        ):
            name = f"review{i}"
            self.config["reviewer"] = script(
                f"import sys\nassert '{self.head}' in sys.stdin.read()\n{edit}\nprint({answer!r})"
            )
            runner = Orchestrator(Pool(self.repo, self.base / name), self.config, 1, 10)
            if i < 4:
                with self.assertRaises((ValueError, RuntimeError)):
                    runner.execute([task("a")], "HEAD", name)
                self.assertFalse(git(self.repo, "branch", "--list", "agents/" + name))
            else:
                self.assertTrue(
                    runner.execute([task("a")], "HEAD", name)["review"]["approved"]
                )

    def test_planner_parallel_and_handoff(self):
        plan = [task("a"), task("b"), task("c", ["a", "b"])]
        self.config["planner"] = script(
            "import sys; assert 'demo' in sys.stdin.read(); print("
            + repr(json.dumps(plan))
            + ")"
        )
        for key, other in [("a", "b"), ("b", "a")]:
            self.config["workers"][key] = script(f"""
import time,sys
from pathlib import Path
assert "edit {key}" in sys.stdin.read()
Path('{key}').write_text('{key}')
while not Path('../../{other}/work/{other}').exists():
    time.sleep(0.02)
print('{{"usage":{{"input_tokens":42}},"total_cost_usd":0.125}}')
""")
        self.config["workers"]["c"] = script(
            "open('c','w').write(open('a').read()+open('b').read())"
        )
        draft = plan_goal("demo", self.config, self.repo, self.base, 10)
        status = self.runner.execute(
            json.loads(Path(draft["plan"]).read_text()), "HEAD", "trial"
        )
        self.assertEqual(status["state"], "complete")
        self.assertEqual(status["reported_cost_usd"], 0.25)
        self.assertEqual(status["workers_reporting_cost"], 2)
        self.assertEqual(status["tasks"]["a"]["usage"]["input_tokens"], 42)
        self.assertEqual(status["tasks"]["c"]["base"], status["tasks"]["b"]["commit"])
        self.assertEqual(git(self.repo, "show", "agents/trial:c"), "ab")
        self.assertEqual(git(self.repo, "rev-parse", "main"), self.head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertTrue(
            all(t["state"] == "done" for t in self.pool.coordinator.board()["tasks"])
        )

    def assert_rejected(self, plan=None):
        with self.assertRaises(RuntimeError):
            self.runner.execute(plan or [task("a")], "HEAD", "trial")
        self.assertFalse(git(self.repo, "branch", "--list", "agents/trial"))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.head)
        status = json.loads((self.pool.root / ".run.json").read_text())
        self.assertEqual(status["state"], "failed")
        self.assertFalse(
            any(t["state"] == "running" for t in self.pool.coordinator.board()["tasks"])
        )
        return status

    def test_retry_only_clean_failure(self):
        self.config["retries"] = 1
        self.config["workers"]["a"] = script("""from pathlib import Path
import sys
marker=Path("../attempt")
print('{"usage":{"input_tokens":8}}')
if not marker.exists():
    marker.touch()
    sys.exit(1)
Path("a").write_text("a")
""")
        task_result = self.runner.execute([task("a")], "HEAD", "retry")["tasks"]["a"]
        self.assertEqual(len(task_result["attempts"]), 2)
        self.assertEqual(task_result["usage"]["input_tokens"], 16)

    def test_ignored_artifacts_prevent_retry(self):
        git(self.repo, "config", "core.excludesFile", str(self.base / "ignore"))
        (self.base / "ignore").write_text("ignored\n")
        self.config["retries"] = 1
        self.config["workers"]["a"] = script(
            "open('ignored','w').write('a'); raise SystemExit(2)"
        )
        self.assertEqual(len(self.assert_rejected()["tasks"]["a"]["attempts"]), 1)

    def test_partial_failure_is_not_retried(self):
        self.config["retries"] = 2
        self.config["workers"]["a"] = script(
            "open('a','w').write('a'); raise SystemExit(2)"
        )
        self.assertEqual(len(self.assert_rejected()["tasks"]["a"]["attempts"]), 1)

    def test_resume_reuses_only_verified_work(self):
        self.config["workers"]["b"] = script("open('b','w').write('b')")
        gate = self.base / "gate"
        self.config["checks"].append(
            [
                sys.executable,
                "-c",
                f"from pathlib import Path; assert not Path('b').exists() or Path({str(gate)!r}).exists()",
            ]
        )
        result = self.assert_rejected([task("a"), task("b", ["a"])])
        self.assertEqual(result["tested_order"], ["a"])
        self.assertEqual(
            git(self.repo, "rev-parse", result["checkpoint_ref"]),
            result["tasks"]["a"]["commit"],
        )
        with self.assertRaises(ValueError):
            resume_plan(self.pool.root, self.repo, dict(self.config, retries=1))
        remaining, base, original = resume_plan(self.pool.root, self.repo, self.config)
        self.assertEqual(original, self.head)
        self.assertEqual(remaining, [task("b")])
        self.assertEqual(base, git(self.repo, "rev-parse", result["checkpoint_ref"]))
        gate.touch()
        pool = Pool(self.repo, self.base / "new")
        resumed = Orchestrator(pool, self.config, 2, 10).execute(
            remaining, base, "resumed"
        )
        self.assertEqual(resumed["tested_order"], ["b"])
        self.assertEqual(git(self.repo, "show", "agents/resumed:a"), "a")
        self.assertEqual(git(self.repo, "show", "agents/resumed:b"), "b")

    def test_out_of_scope(self):
        self.config["workers"]["a"] = script("open('bad','w').write('bad')")
        self.assertIn("outside", self.assert_rejected()["tasks"]["a"]["error"])

    def test_timeout(self):
        self.runner.timeout = 1
        self.config["workers"]["a"] = script("import time; time.sleep(30)")
        self.assertIn("timed out", self.assert_rejected()["tasks"]["a"]["error"])

    def test_failed_checks_leave_branch_unpublished(self):
        self.config["workers"]["b"] = script("open('b','w').write('b')")
        self.config["checks"].append(
            [sys.executable, "-c", "import os; assert not os.path.exists('b')"]
        )
        result = self.assert_rejected([task("a"), task("b", ["a"])])
        self.assertEqual(result["tasks"]["a"]["state"], "tested")
        self.assertEqual(result["tasks"]["b"]["state"], "failed")

    def test_cli_preview_and_execute(self):
        plan = self.base / "tasks.json"
        plan.write_text(json.dumps([task("a")]))
        config = self.base / "config.json"
        config.write_text(json.dumps(self.config))
        root = self.base / "session"
        args = [
            sys.executable,
            str(Path(__file__).with_name("orchestrator.py")),
            "--repo",
            str(self.repo),
            "--root",
            str(root),
            "--config",
            str(config),
            "--plan",
            str(plan),
        ]
        self.assertFalse(json.loads(subprocess.check_output(args))["executed"])
        self.assertFalse(root.exists())
        report = json.loads(subprocess.check_output([*args, "--accept-tested", "demo"]))
        self.assertEqual(report["tasks"]["a"]["checks_passed"], 1)
        self.assertEqual(json.loads((root / ".run.json").read_text()), report)
        self.assertIsNone(report["reported_cost_usd"])
        self.assertEqual(git(self.repo, "show", "agents/demo:a"), "a")

    def test_check_cannot_change_candidate(self):
        self.config["checks"].append(
            [sys.executable, "-c", "open('a','w').write('altered')"]
        )
        self.assertIn("changed the candidate", self.assert_rejected()["error"])

    def test_existing_branch(self):
        git(self.repo, "branch", "agents/trial")
        with self.assertRaises(ValueError):
            self.runner.execute([task("a")], "HEAD", "trial")
        self.assertEqual(git(self.repo, "rev-parse", "agents/trial"), self.head)

    def test_untrusted_plan(self):
        for plan in [
            [task("a", ["a"])],
            [task("a"), task("a")],
            [task("unknown")],
            [dict(task("a"), paths=["../b"])],
            [dict(task("a"), argv=["true"])],
        ]:
            with self.assertRaises(ValueError):
                validate(plan, self.config)


if __name__ == "__main__":
    unittest.main()
