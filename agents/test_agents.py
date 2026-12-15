import asyncio
import multiprocessing
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from scion_agents import Pool


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo)


def race_claim(repo, root, name, barrier, results):
    q = Pool(repo, root).coordinator
    barrier.wait(timeout=30)
    results.put(q.claim(name, name, "one")["claimed"])


class Workspaces(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "shared.txt").write_text("base\n")
        (self.repo / ".gitignore").write_text("ignored\n")
        git(self.repo, "add", ".")
        git(
            self.repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "base",
        )
        self.pool = Pool(self.repo, self.root / "agents")

    def create(self, name, backend="git"):
        return Path(self.pool.create(name, "edit files", backend, "main")["path"])

    def test_isolation_and_overlap(self):
        with ThreadPoolExecutor(2) as workers:
            a, b = workers.map(self.create, ["alpha", "beta"])
        (a / "shared.txt").write_text("a\n")
        self.assertEqual((b / "shared.txt").read_text(), "base\n")
        (b / "shared.txt").write_text("b\n")
        self.assertEqual(
            self.pool.report()["overlaps"], {"shared.txt": ["alpha", "beta"]}
        )
        with self.assertRaises(ValueError):
            self.pool.bridge("alpha", "beta")
        self.assertEqual((b / "shared.txt").read_text(), "b\n")
        self.assertFalse(git(self.repo, "status", "--porcelain"))

    def test_patch_roundtrip(self):
        a, b = self.create("a"), self.create("b")
        (a / "shared.txt").unlink()
        binary = "new file\nwith space"
        (a / binary).write_bytes(b"abc\0def")
        (a / "ignored").write_text("ignored")
        git(a, "add", "-u")
        index = git(a, "write-tree")
        first = self.pool.bridge("a", "b")
        self.assertTrue((b / "shared.txt").exists())
        self.assertEqual(index, git(a, "write-tree"))
        (a / "more").write_text("more")
        with self.assertRaises(ValueError):
            self.pool.bridge("a", "b", first["sha256"])
        self.assertFalse((b / "more").exists())
        preview = self.pool.bridge("a", "b")
        self.assertTrue(self.pool.bridge("a", "b", preview["sha256"])["applied"])
        self.assertFalse((b / "shared.txt").exists())
        self.assertFalse((b / "ignored").exists())
        self.assertEqual((b / binary).read_bytes(), b"abc\0def")
        self.assertEqual(git(b, "diff", "--cached"), b"")

    def test_staged_target_and_tampered_preview(self):
        a, b = self.create("a"), self.create("b")
        (a / "shared.txt").write_text("new\n")
        preview = self.pool.bridge("a", "b")
        (b / "shared.txt").write_text("staged\n")
        git(b, "add", "shared.txt")
        (b / "shared.txt").write_text("base\n")
        with self.assertRaises(ValueError):
            self.pool.bridge("a", "b", preview["sha256"])
        self.assertEqual(git(b, "show", ":shared.txt"), b"staged\n")
        Path(preview["patch"]).write_bytes(b"bad")
        with self.assertRaises(ValueError):
            self.pool.bridge("a")

    def test_rename_and_committed_changes(self):
        a, b = self.create("a"), self.create("b")
        (a / "shared.txt").rename(a / "renamed")
        git(a, "add", "-A")
        git(
            a,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "rename",
        )
        preview = self.pool.bridge("a", "b")
        self.pool.bridge("a", "b", preview["sha256"])
        self.assertEqual((b / "renamed").read_text(), "base\n")
        self.assertFalse((b / "shared.txt").exists())

    def test_validation(self):
        for name in ("../escape", "-root", "", "a/b"):
            with self.assertRaises(ValueError):
                self.create(name)
        with self.assertRaises(ValueError):
            self.pool.create("ok", "test", "git", "--help")
        self.create("ok")
        with self.assertRaises(ValueError):
            self.create("ok")
        with self.assertRaises(ValueError):
            Pool(self.repo, self.repo / "bad")
        with self.assertRaises(ValueError):
            Pool(self.root, self.pool.root)

    def test_metadata_excluded(self):
        a = self.create("a")
        (a / ".scion").mkdir()
        (a / ".scion/token").write_text("private")
        with self.assertRaises(ValueError):
            self.pool.bridge("a")

    def test_queue_and_dependencies(self):
        for name in ("a", "b", "c"):
            self.create(name)
        q = self.pool.coordinator
        q.create("lib", "library", ["src/core"])
        q.create("nested", "edit", ["src/core/lib.rs"])
        q.create("independent", "tests", ["src/core_tests"])
        q.create("final", "ship", ["docs"], ["lib", "independent"])
        first = q.claim("a", "alice")
        self.assertEqual(first["task"]["id"], "lib")
        self.assertEqual(q.claim("a", "other")["workspace_busy"], "lib")
        second = q.claim("b", "bob")
        self.assertEqual(second["task"]["id"], "independent")
        self.assertFalse(q.claim("c", "charlie")["claimed"])
        q.update("lib", first["lease"], "complete", note="tested")
        restarted = Pool(self.repo, self.pool.root).coordinator
        board = restarted.board()["tasks"]
        self.assertEqual(board[0]["note"], "tested")
        self.assertEqual(board[1]["state"], "ready")
        self.assertEqual(board[3]["waiting_for"], ["independent"])
        restarted.update("independent", second["lease"], "complete")
        self.assertTrue(q.claim("c", "charlie", "final")["claimed"])

    def test_planned_overlap_before_claim(self):
        q = self.pool.coordinator
        q.create("a", "module", ["src/api", "src/api/read"])
        q.create("b", "api", ["src/api/write", "guide"])
        q.create("c", "guide", ["src/api_v2", "guide"])
        board = q.board()
        self.assertEqual(
            board["planned_overlaps"], {"src/api": ["a", "b"], "guide": ["b", "c"]}
        )
        self.assertTrue(all(t["state"] == "ready" for t in board["tasks"]))
        self.create("a")
        lease = q.claim("a", "owner", "b")["lease"]
        self.assertEqual(q.board()["tasks"][0]["conflicts"], {"b": ["src/api"]})
        q.update("b", lease, "complete")
        self.assertEqual(q.board()["planned_overlaps"], {})

    def test_expiry_and_stale_owner(self):
        self.create("a")
        self.create("b")
        q = self.pool.coordinator
        now = 100
        q.clock = lambda: now
        q.create("test", "write tests", ["tests"])
        old = q.claim("a", "agent", ttl=30)["lease"]
        now = 125
        q.update("test", old, "renew", ttl=30)
        now = 130
        self.assertFalse(q.claim("b", "next")["claimed"])
        now = 155
        self.assertTrue(q.board()["tasks"][0]["expired"])
        for action in ("renew", "release", "complete"):
            with self.assertRaises(ValueError):
                q.update("test", old, action)
        new = q.claim("b", "next")["lease"]
        self.assertNotEqual(old, new)
        with self.assertRaises(ValueError):
            q.update("test", old, "complete")
        self.assertEqual(q.update("test", new, "release")["state"], "ready")
        self.assertTrue(q.claim("a", "again")["claimed"])

    def test_scope_and_invalid_tasks(self):
        a, b = self.create("a"), self.create("b")
        q = self.pool.coordinator
        for path in ("../escape", "/tmp", "a//b", "a/.", ".git/config", ".Scion", "*"):
            with self.assertRaises(ValueError):
                q.create("edit", "edit", [path])
        with self.assertRaises(ValueError):
            q.create("edit", "edit", ["src"], ["edit"])
        q.create("edit", "edit", ["src"])
        with self.assertRaises(ValueError):
            q.create("edit", "duplicate", ["src"])
        lease = q.claim("a", "agent")["lease"]
        (a / "other").write_text("outside")
        (b / "src").mkdir()
        (b / "src/mod.rs").write_text("conflict")
        warnings = self.pool.report()["scope_warnings"]
        self.assertEqual(
            [(w["kind"], w["path"]) for w in warnings],
            [("outside_scope", "other"), ("reserved_elsewhere", "src/mod.rs")],
        )
        q.update("edit", lease, "release")
        self.assertEqual(self.pool.report()["scope_warnings"], [])

    def test_claim_race_across_processes(self):
        self.create("a")
        self.create("b")
        q = self.pool.coordinator
        q.create("one", "edit", ["shared.txt"])
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(2)
        results = ctx.Queue()
        children = [
            ctx.Process(
                target=race_claim,
                args=(self.repo, self.pool.root, name, barrier, results),
            )
            for name in ("a", "b")
        ]
        for child in children:
            child.start()
        for child in children:
            child.join(45)
            if child.is_alive():
                child.terminate()
                child.join()
            self.assertEqual(child.exitcode, 0)
        self.assertEqual(
            sorted(results.get(timeout=3) for _ in children), [False, True]
        )
        self.assertEqual(q.board()["tasks"][0]["state"], "running")

    def test_stdio(self):
        async def scenario():
            params = StdioServerParameters(
                command=sys.executable,
                args=[
                    str(Path(__file__).with_name("scion_agents.py").resolve()),
                    "--repo",
                    str(self.repo),
                    "--root",
                    str(self.pool.root),
                ],
            )
            async with (
                stdio_client(params) as streams,
                ClientSession(*streams) as session,
            ):
                await session.initialize()
                self.assertEqual(
                    {t.name for t in (await session.list_tools()).tools},
                    {
                        "workspace_create",
                        "workspace_list",
                        "task_create",
                        "task_list",
                        "run_status",
                        "task_claim",
                        "task_update",
                        "patch_preview",
                        "patch_apply",
                    },
                )
                for name in ("a", "b"):
                    result = await session.call_tool(
                        "workspace_create", {"name": name, "task": "test"}
                    )
                    self.assertFalse(result.isError, result.content)

                async def call(tool, **params):
                    response = await session.call_tool(tool, params)
                    self.assertFalse(response.isError, response.content)
                    return response.structuredContent

                await call(
                    "task_create", task_id="first", title="Add extra", paths=["extra"]
                )
                await call(
                    "task_create",
                    task_id="next",
                    title="Review",
                    paths=["extra"],
                    depends_on=["first"],
                )
                self.assertEqual(await call("run_status"), {"state": "idle"})
                claim = await call("task_claim", workspace="a", agent="worker")
                self.assertTrue(claim["claimed"])
                blocked = await call(
                    "task_claim", workspace="b", agent="reviewer", task_id="next"
                )
                self.assertEqual(blocked["task"]["waiting_for"], ["first"])
                self.assertEqual(blocked["task"]["conflicts"], {"first": ["extra"]})
                board = await call("task_list")
                self.assertNotIn(claim["lease"], str(board))
                await call(
                    "task_update",
                    task_id="first",
                    action="complete",
                    lease=claim["lease"],
                    note="review extra",
                )
                self.assertEqual(
                    (await call("task_list"))["tasks"][1]["state"], "ready"
                )
                (Path(self.pool.info("a")["path"]) / "extra").write_text("new")
                report = await session.call_tool("workspace_list", {})
                self.assertIsNotNone(report.structuredContent, report.content)
                self.assertEqual(len(report.structuredContent["workspaces"]), 2)
                args = {"source": "a", "target": "b"}
                preview = await session.call_tool("patch_preview", args)
                self.assertFalse(preview.isError, preview.content)
                args["sha256"] = preview.structuredContent["sha256"]
                applied = await session.call_tool("patch_apply", args)
                self.assertTrue(applied.structuredContent["applied"])
                self.assertTrue((Path(self.pool.info("b")["path"]) / "extra").exists())

        asyncio.run(scenario())

    @unittest.skipUnless(
        os.getenv("SCION_AGENTS_FIXTURE"), "requires ephemeral TestCluster"
    )
    def test_native(self):
        a, b = self.create("native", "scion"), self.create("git")
        q = self.pool.coordinator
        q.create("author", "Update native file", ["shared.txt"])
        q.create("review", "Review Git changes", ["shared.txt"], ["author"])
        writer = q.claim("native", "alice")
        self.assertTrue(writer["claimed"])
        self.assertFalse(q.claim("git", "bob", "review")["claimed"])
        (a / "shared.txt").write_text("from Scion\n")
        result = self.pool.bridge("native", "git")
        self.assertEqual(result["files"], ["shared.txt"])
        q.update("author", writer["lease"], "complete", note=result["sha256"])
        review = q.claim("git", "bob", "review")
        self.assertTrue(review["claimed"])
        self.pool.bridge("native", "git", result["sha256"])
        self.assertEqual((b / "shared.txt").read_text(), "from Scion\n")
        self.assertEqual(
            self.pool.report()["scope_warnings"],
            [
                {
                    "task": "review",
                    "workspace": "native",
                    "path": "shared.txt",
                    "kind": "reserved_elsewhere",
                }
            ],
        )
        q.update("review", review["lease"], "complete")
        c = self.create("receiver", "scion")
        result = self.pool.bridge("git", "receiver")
        self.pool.bridge("git", "receiver", result["sha256"])
        self.assertEqual((c / "shared.txt").read_text(), "from Scion\n")
        self.assertEqual(self.pool.changes("receiver"), ["shared.txt"])


if __name__ == "__main__":
    unittest.main()
