"""Mission Control with an explicit client allowlist for IPv4 LAN access."""

import argparse
import fcntl
import json
import mimetypes
import re
import secrets
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import scheduler
from agent_memory import Memory
from mission_demo import demo
from orchestrator import Orchestrator, RunStopped, plan_goal, validate
from recovery import resume_plan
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
        self.goals = not self.demo and plan is None
        self.draft = {}
        if self.goals:
            if (
                not self.config.get("planner")
                or not self.config.get("workers")
                or not self.config.get("checks")
            ):
                raise ValueError("Goals require planner, workers and checks")
            self.plan = []
        else:
            validate(self.plan, self.config)
        marker = self.base / ".mission-source"
        if marker.exists() and marker.read_text() != str(self.repo):
            raise ValueError("Use a separate directory for each project")
        marker.write_text(str(self.repo))
        scheduler.validate_scheduler(self.config)
        self.memory = Memory(self.base) if self.goals else None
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

    def remember(self, body):
        with self.cond:
            if (
                not self.memory
                or self.current
                or self.draft.get("state") in ("planning", "ready")
            ):
                raise ValueError(
                    "Pamięć jest zablokowana do zakończenia misji lub odrzucenia planu."
                )
            if body["action"] == "forget":
                self.memory.forget(body["note"])
                return {"removed": True}
            source = body.get("source")
            if source is not None and source not in self.runs():
                raise ValueError("Nieznany przebieg")
            return {"note": self.memory.add(body["kind"], body["text"], source)}

    def propose(self, goal, memory_ids=None):
        if (
            not self.goals
            or not isinstance(goal, str)
            or not 1 <= len(goal.strip()) <= 3000
        ):
            raise ValueError("Podaj cel o długości do 3000 znaków.")
        with self.cond:
            if self.current or self.draft.get("state") == "planning":
                raise ValueError("Trwa inna operacja.")
            if memory_ids is not None and memory_ids != [
                n["id"] for n in self.memory.notes
            ]:
                raise ValueError(
                    "Pamięć zmieniła się. Sprawdź wpisy i ponów planowanie."
                )
            root = self.base / ("draft-" + secrets.token_hex(10))
            draft = {"state": "planning", "goal": goal.strip(), "id": root.name}
            self.draft = draft
            self.plan = []
            threading.Thread(
                target=self.prepare, args=(root, draft), daemon=False
            ).start()
            return {"draft": root.name}

    def prepare(self, root, draft):
        try:
            pool = Pool(self.repo, root)
            checkout = pool.create("planner", "Plan", "git", "HEAD")
            result = plan_goal(
                draft["goal"],
                self.config,
                Path(checkout["path"]),
                root,
                600,
                self.memory.notes,
                [self.base / key for key in self.runs()[:30]],
            )
            tasks = read(root / "plan.json", [])
            validate(tasks, self.config)
            with self.cond:
                self.plan = tasks
                draft.update(
                    state="ready",
                    base=checkout["base"],
                    usage=result["usage"],
                    routing=result["routing"],
                )
        except (
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
            KeyError,
            AttributeError,
            subprocess.SubprocessError,
        ) as exc:
            with self.cond:
                draft.update(state="failed", error=str(exc)[:400])
        finally:
            with self.cond:
                self.cond.notify_all()

    def simulate(self, key):
        with self.cond:
            if "scheduler" not in self.config or key not in self.runs():
                raise ValueError("Unknown scheduling preview")
            plan = read(self.base / key / "plan.json", [])
            validate(plan, self.config)
            _, routing = scheduler.route(
                plan, self.config, [self.base / k for k in self.runs()[:30]]
            )
            return {"routing": routing}

    def action(self, action, key, approval=None):
        with self.cond:
            if (
                action == "discard"
                and self.goals
                and self.draft.get("state") == "ready"
                and approval == self.draft["id"]
            ):
                self.draft = {}
                self.plan = []
                return {"id": None}
            if action == "recover":
                if (
                    not self.goals
                    or self.current
                    or self.draft.get("state") in ("planning", "ready")
                    or key not in self.runs()
                ):
                    raise ValueError("Nie można przygotować wznowienia")
                previous = self.base / key
                plan, base, original = resume_plan(previous, self.repo, self.config)
                validate(plan, self.config)
                plan, routing = scheduler.route(
                    plan, self.config, [self.base / k for k in self.runs()[:30]]
                )
                validate(plan, self.config)
                self.plan = plan
                self.draft = {
                    "state": "ready",
                    "id": "draft-" + secrets.token_hex(10),
                    "goal": read(previous / ".run.json", {}).get("goal", key),
                    "base": base,
                    "review_base": original,
                    "resumed_from": key,
                    "routing": routing,
                }
                return {"draft": self.draft["id"]}
            if action == "start" and self.current is None:
                if self.goals and (
                    self.draft.get("state") != "ready" or approval != self.draft["id"]
                ):
                    raise ValueError("Plan jest nieaktualny. Sprawdź najnowszy plan.")
                key = time.strftime("run-%Y%m%d-%H%M%S-") + secrets.token_hex(3)
                root = self.base / key
                pool = Pool(self.repo, root)
                (root / "plan.json").write_text(json.dumps(self.plan))
                runner = Orchestrator(
                    pool, self.config, self.jobs, 600, self.checkpoint
                )
                if self.goals:
                    runner.status["routing"] = self.draft.get("routing", {})
                    runner.notes = tuple(self.memory.notes)
                    runner.status["memory_ids"] = [note["id"] for note in runner.notes]
                    runner.status["goal"] = self.draft["goal"]
                    if "resumed_from" in self.draft:
                        runner.status.update(
                            resumed_from=self.draft["resumed_from"],
                            review_base=self.draft["review_base"],
                        )
                    else:
                        runner.status["planner_usage"] = self.draft["usage"]
                    self.draft["state"] = "accepted"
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
            runner.execute(self.plan, self.draft.get("base", "HEAD"), key)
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
            draft_view = key == "draft"
            if draft_view:
                key = None
            ids = self.runs()
            key = key or self.current or next(iter(ids), None)
            if key and key not in ids:
                raise ValueError("Nieznany przebieg")
            result = {
                "demo": self.demo,
                "scheduler": "scheduler" in self.config,
                "memory": list(self.memory.notes) if self.memory else [],
                "planner": self.config["planner"]["driver"] if self.goals else None,
                "draft": dict(self.draft),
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
            if key and not (
                self.goals
                and self.draft.get("state") in ("planning", "ready", "failed")
                and draft_view
            ):
                root = self.base / key
                status = read(root / ".run.json", {})
                result["plan"] = read(root / "plan.json", [])
                if key != self.current and status.get("state") in (
                    "running",
                    "starting",
                ):
                    status["state"] = "interrupted"
                result["run"] = status
            if draft_view and not result.get("run"):
                result["id"] = None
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
        local = self.connection.getsockname()[0]
        peer = self.client_address[0]
        return (
            peer in getattr(self.server, "clients", {"127.0.0.1"})
            and self.headers.get("Host") == f"{local}:{self.server.server_port}"
        )

    def project(self, write=False):
        projects = getattr(self.server, "projects", {})
        name = self.headers.get("X-Scion-Project")
        if not projects:
            if name:
                raise ValueError("Unknown project")
            return None, self.server.missions
        if name is None and not write:
            name = next(iter(projects))
        if name not in projects:
            raise ValueError("Select a configured project")
        return name, projects[name]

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
            name, missions = self.project()
            if url.path == "/state":
                state = missions.state(key)
                if name:
                    state.update(project=name, projects=list(self.server.projects))
                return self.respond(state)
            if url.path == "/patch":
                return self.respond(missions.patch(key, query["task"][0]))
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
            if not 0 < size <= 16384:
                raise ValueError("Invalid size")
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise TypeError("Invalid input")
            _, missions = self.project(write=True)
            if body["action"] == "simulate":
                return self.respond(missions.simulate(body["id"]))
            if body["action"] in ("remember", "forget"):
                return self.respond(missions.remember(body))
            if body["action"] == "plan":
                return self.respond(
                    missions.propose(body.get("goal"), body.get("memory_ids", []))
                )
            return self.respond(
                missions.action(body["action"], body.get("id"), body.get("approval"))
            )
        except (
            KeyError,
            TypeError,
            ValueError,
            OSError,
            RuntimeError,
            subprocess.SubprocessError,
        ) as e:
            return self.respond({"error": str(e)}, 409)


def load_projects(manifest, root, jobs):
    entries = json.loads(manifest.read_text())
    if not isinstance(entries, dict) or not entries:
        raise ValueError("Expected project mapping")
    projects = {}
    seen = set()
    for name, item in entries.items():
        valid(name)
        repo = (manifest.parent / item["repo"]).resolve(strict=True)
        if (
            repo in seen
            or root.resolve().is_relative_to(repo)
            or repo.is_relative_to(root.resolve())
        ):
            raise ValueError("Use distinct repositories outside the mission root")
        if (
            Path(
                run("git", "rev-parse", "--show-toplevel", cwd=repo).decode().strip()
            ).resolve()
            != repo
        ):
            raise ValueError("Expected Git repository root")
        seen.add(repo)
        config = json.loads((manifest.parent / item["config"]).read_text())
        projects[name] = Missions(root / name, repo, config, jobs=jobs)
    return projects


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--bind", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1")
    parser.add_argument("--allow-client", type=IPv4Address, action="append", default=[])
    parser.add_argument("--projects", type=Path)
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--jobs", type=int, choices=range(1, 9), default=2)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--goals", action="store_true")
    args = parser.parse_args()
    if args.bind == "0.0.0.0" and not args.allow_client:
        parser.error("Provide --allow-client for LAN access")
    projects = {}
    if args.projects:
        if args.demo or args.goals or args.repo or args.plan or args.config:
            parser.error("Use --projects alone with --root and server options")
        projects = load_projects(args.projects, args.root, args.jobs)
        missions = next(iter(projects.values()))
    elif args.demo:
        if args.repo or args.config or args.plan or args.goals:
            parser.error("Demo uses a dedicated repository")
        missions = Missions(args.root, jobs=args.jobs)
    elif args.repo and args.config and bool(args.plan) != args.goals:
        missions = Missions(
            args.root,
            args.repo,
            json.loads(args.config.read_text()),
            json.loads(args.plan.read_text()) if args.plan else None,
            args.jobs,
        )
    else:
        parser.error(
            "Use --demo or supply --repo, --config and one of --plan or --goals"
        )
    with ThreadingHTTPServer((args.bind, args.port), Handler) as server:
        server.clients = {"127.0.0.1", *map(str, args.allow_client)}
        server.projects = projects
        server.missions = missions
        if args.demo and not missions.runs():
            missions.action("start", None)
        try:
            server.serve_forever()
        finally:
            for project in projects.values() or [missions]:
                with project.cond:
                    if project.current:
                        project.control = "stopping"
                        project.cond.notify_all()


if __name__ == "__main__":
    main()
