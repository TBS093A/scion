"""Loopback Mission Control. Only the operator's preconfigured plan can run."""

import argparse
import fcntl
import json
import mimetypes
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from mission_demo import demo
from orchestrator import Orchestrator, RunStopped, validate
from scion_agents import Pool, run, valid

WEB = Path(__file__).with_name("web")
ID = re.compile(r"run-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}")


def read(path, default):
    return json.loads(path.read_text()) if path.is_file() else default


class Missions:
    def __init__(self, base, repo=None, config=None, plan=None, jobs=2):
        self.base = base.resolve()
        self.base.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = (self.base / ".mission.lock").open("a")
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.demo = repo is None
        self.repo = (self.base / "cart") if self.demo else repo.resolve()
        self.jobs = jobs
        if self.demo:
            self.plan, self.config = demo()
            if not self.repo.exists():
                self.repo.mkdir()
                for args in [
                    ("init", "-b", "main"),
                    ("config", "user.name", "Scion Demo"),
                    ("config", "user.email", "demo@example.invalid"),
                    ("commit", "--allow-empty", "-m", "Demo"),
                ]:
                    run("git", *args, cwd=self.repo)
        else:
            if self.base.is_relative_to(self.repo):
                raise ValueError("Choose a run directory outside the repository")
            self.plan, self.config = plan, config
        validate(self.plan, self.config)
        marker = self.base / ".mission-source"
        if marker.exists() and marker.read_text() != str(self.repo):
            raise ValueError("Use a separate directory for each project")
        marker.write_text(str(self.repo))
        self.cond = threading.Condition()
        self.current = None
        self.control = "idle"

    def checkpoint(self, final=False):
        with self.cond:
            if self.control == "pausing":
                self.control = "paused"
            while self.control == "paused":
                self.cond.wait()
            if self.control == "stopping":
                raise RunStopped("Zatrzymano na życzenie operatora")

            if final:
                self.control = "publishing"

    def action(self, action, key):
        with self.cond:
            if action == "start" and self.current is None:
                key = time.strftime("run-%Y%m%d-%H%M%S-") + secrets.token_hex(3)
                root = self.base / key
                pool = Pool(self.repo, root)
                (root / "plan.json").write_text(json.dumps(self.plan))
                runner = Orchestrator(
                    pool, self.config, self.jobs, 600, self.checkpoint
                )
                runner.save()
                self.current = key
                self.control = "running"
                threading.Thread(
                    target=self.worker, args=(runner, key), daemon=False
                ).start()
                return {"id": key}
            if not self.current or key != self.current:
                raise ValueError("Nieaktywny przebieg")
            if action == "pause" and self.control == "running":
                self.control = "pausing"
            elif action == "resume" and self.control in ("paused", "pausing"):
                self.control = "running"
            elif action == "stop" and self.control in ("paused", "pausing", "running"):
                self.control = "stopping"
            else:
                raise ValueError("Operacja niedostępna")
            self.cond.notify_all()
            return {"id": key}

    def worker(self, runner, key):
        try:
            runner.execute(self.plan, "HEAD", key)
        except RunStopped:
            pass
        except (RuntimeError, ValueError, OSError) as exc:
            if "error" not in runner.status:
                runner.status["error"] = str(exc)
        finally:
            with self.cond:
                if runner.status["state"] in ("starting", "running"):
                    runner.status.update(
                        state="failed",
                        error=runner.status.get(
                            "error", "Nie udało się uruchomić planu"
                        ),
                        finished_at=time.time(),
                    )
                    runner.save()
                self.current = None
                self.control = "idle"
                self.cond.notify_all()

    def runs(self):
        return sorted(
            (
                p.name
                for p in self.base.glob("run-*")
                if ID.fullmatch(p.name)
                and not p.is_symlink()
                and (p / ".run.json").is_file()
            ),
            reverse=True,
        )

    def state(self, key):
        with self.cond:
            ids = self.runs()
            key = key or self.current or next(iter(ids), None)
            if key and key not in ids:
                raise ValueError("Nieznany przebieg")
            result = {
                "demo": self.demo,
                "repo": self.repo.name,
                "ids": ids,
                "id": key,
                "current": self.current,
                "plan": self.plan,
                "control": self.control if key == self.current else "idle",
                "next": self.plan,
                "jobs": self.jobs,
                "checks": len(self.config["checks"]),
                "drivers": {w: v["driver"] for w, v in self.config["workers"].items()},
            }
            if key:
                root = self.base / key
                status = read(root / ".run.json", {})
                result["plan"] = read(root / "plan.json", [])
                if key != self.current and status.get("state") in (
                    "running",
                    "starting",
                ):
                    status["state"] = "interrupted"
                result["run"] = status
            return result

    def patch(self, key, task):
        if key not in self.runs():
            raise ValueError("Nieznany przebieg")
        root = self.base / key
        entry = read(root / ".run.json", {})["tasks"][valid(task)]
        sha = entry["sha256"]
        if not re.fullmatch("[a-f0-9]{64}", sha):
            raise ValueError("Invalid patch")
        path = root / task / (sha + ".patch")
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("Invalid patch")
        with path.open("rb") as f:
            data = f.read(65537)
        return {
            "text": data[:65536].decode(errors="replace"),
            "truncated": len(data) > 65536,
        }


class Handler(BaseHTTPRequestHandler):
    def respond(self, value, code=200, mime="application/json"):
        data = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def allowed(self):
        return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

    def do_GET(self):
        if not self.allowed():
            return self.respond({}, 403)
        url = urlsplit(self.path)
        if url.path in ("/", "/app.js", "/style.css"):
            path = WEB / ("index.html" if url.path == "/" else url.path[1:])
            return self.respond(
                path.read_bytes(), mime=mimetypes.guess_type(str(path))[0]
            )
        query = parse_qs(url.query)
        key = query.get("id", [""])[0]
        try:
            if url.path == "/state":
                return self.respond(self.server.missions.state(key))
            if url.path == "/patch":
                return self.respond(self.server.missions.patch(key, query["task"][0]))
        except (OSError, ValueError, KeyError):
            return self.respond({"error": "Brak danych"}, 404)
        return self.respond({}, 404)

    def do_POST(self):
        if (
            not self.allowed()
            or self.headers.get("Origin") != "http://" + self.headers["Host"]
            or self.headers.get("X-Scion") != "control"
            or self.path != "/control"
        ):
            return self.respond({}, 403)
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 1024:
                raise ValueError("Invalid size")
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise TypeError("Invalid input")
            return self.respond(
                self.server.missions.action(body["action"], body.get("id"))
            )
        except (KeyError, TypeError, ValueError, OSError) as e:
            return self.respond({"error": str(e)}, 409)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--jobs", type=int, choices=range(1, 9), default=2)
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    if args.demo:
        if args.repo or args.config or args.plan:
            parser.error("Demo uses a dedicated repository")
        missions = Missions(args.root, jobs=args.jobs)
    elif args.repo and args.config and args.plan:
        missions = Missions(
            args.root,
            args.repo,
            json.loads(args.config.read_text()),
            json.loads(args.plan.read_text()),
            args.jobs,
        )
    else:
        parser.error("Use --demo or supply --repo, --plan and --config")
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.missions = missions
        if args.demo and not missions.runs():
            missions.action("start", None)
        try:
            server.serve_forever()
        finally:
            with missions.cond:
                if missions.current:
                    missions.control = "stopping"
                    missions.cond.notify_all()


if __name__ == "__main__":
    main()
