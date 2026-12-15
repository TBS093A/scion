import asyncio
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
                        "patch_preview",
                        "patch_apply",
                    },
                )
                for name in ("a", "b"):
                    result = await session.call_tool(
                        "workspace_create", {"name": name, "task": "test"}
                    )
                    self.assertFalse(result.isError, result.content)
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
        (a / "shared.txt").write_text("from Scion\n")
        result = self.pool.bridge("native", "git")
        self.assertEqual(result["files"], ["shared.txt"])
        self.pool.bridge("native", "git", result["sha256"])
        self.assertEqual((b / "shared.txt").read_text(), "from Scion\n")
        c = self.create("receiver", "scion")
        result = self.pool.bridge("git", "receiver")
        self.pool.bridge("git", "receiver", result["sha256"])
        self.assertEqual((c / "shared.txt").read_text(), "from Scion\n")
        self.assertEqual(self.pool.changes("receiver"), ["shared.txt"])


if __name__ == "__main__":
    unittest.main()
