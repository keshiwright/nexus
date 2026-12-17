"""Single-user loopback dashboard for the offline PM."""
import json
import secrets
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from .mock_pm import MockPM, _identifier, _plan, submit_demo
from .organization import EMPLOYEES, ROLES
from .policy import Approval, Scope
from .conversation import Conversations, REACTIONS

ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/chat.js": ("chat.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}
TEAM = {e.employee_id: dict(name=e.display_name, role=ROLES[e.role].name) for e in EMPLOYEES}
RUNNABLE = {"planning", "active", "paused"}


class Dashboard:
    """Only the timer is transient. Each sandbox owns one verified PM pair."""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.projects = {}
        self.chat = Conversations(self.root)
        self.timers = {}
        self.errors = {}
        for path in sorted(self.root.iterdir(), key=lambda p: p.stat().st_ctime):
            if path.is_dir() and (path / "pm.sqlite").is_file():
                self.projects[_identifier(path.name)] = MockPM(path)

    def create(self, data):
        if data.keys() == {"demo"}:
            case = data["demo"]
            if case not in tuple("ABCDEF"):
                raise ValueError
            project = f"demo-{case}-{secrets.token_hex(3)}"
        elif data.keys() == {"project", "objective", "tasks", "budget"}:
            case = None
            project, budget = data["project"], data["budget"]
            if type(budget) is not int or not 1 <= budget <= 1000000:
                raise ValueError
            _plan(project, data["objective"], data["tasks"])
        else:
            raise ValueError
        path = self.root / project
        path.mkdir()
        pm = MockPM(path)
        if case:
            submit_demo(pm, case, project)
        else:
            pm.submit(project, data["objective"], data["tasks"])
            pm.resources.budget(project, budget)
            for task in data["tasks"]:
                pm.resources.budget(project, 30, task=task["id"])
        self.projects[project] = pm
        return project

    def view(self, project=None, *, chat_command=None):
        if project is None:
            project = next(reversed(self.projects), None)
        result = dict(projects=list(reversed(self.projects)), team=TEAM, state=None)
        if project:
            pm = self.projects[project]
            state = pm.snapshot(project)
            state.pop("script")
            result.update(state=state, ledger=pm.resources.snapshot(),
                          running=project in self.timers, error=self.errors.get(project))
        result.update(messages=self.chat.history(result, chat_command), reactions=list(REACTIONS))
        return result

    def command(self, data):
        if type(data) is not dict:
            raise ValueError
        if "action" not in data:
            return self.create(data)
        if data["action"] in ("message", "react"):
            project = data["project"]
            if project != "":
                _identifier(project)
            self.view(project, chat_command=data)
            return project
        project = _identifier(data["project"])
        pm = self.projects[project]
        action = data["action"]
        if action == "approve" and data.keys() == {"action", "project", "digest"}:
            scope = Scope("owner", project, "plan", "approve", data["digest"])
            pm.approve(project, Approval(scope, True, True))
        elif data.keys() != {"action", "project"}:
            raise ValueError
        elif action == "pause":
            self.timers.pop(project, None)
        elif (action in ("start", "step") and project not in self.timers
              and pm.snapshot(project)["status"] in RUNNABLE):
            self.errors.pop(project, None)
            if action == "step":
                self.advance(project)
            else:
                self.timers[project] = time.monotonic()
        else:
            raise ValueError
        return project

    def advance(self, project):
        pm = self.projects[project]
        moved = pm.step(project)
        status = pm.snapshot(project)["status"]
        if status == "uncertain":
            # Exercise the same durable recovery boundary as demo E.
            self.projects[project] = MockPM(self.root / project)
        if not moved or status not in RUNNABLE:
            self.timers.pop(project, None)

    def tick(self):
        for project, due in list(self.timers.items()):
            if time.monotonic() >= due:
                self.timers[project] = time.monotonic() + 1.5
                try:
                    self.advance(project)
                except (ValueError, OSError, sqlite3.Error, KeyError):
                    self.timers.pop(project, None)
                    self.errors[project] = "Scheduler stopped. Check the local stores."


class Handler(BaseHTTPRequestHandler):
    timeout = 3

    def log_message(self, *args):
        pass  # Never log request data.

    def reply(self, value, status=200, mime="application/json"):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; "
                         "base-uri 'none'; object-src 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        app = self.server.app
        try:
            if self.command == "POST":
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 65536:
                    raise ValueError
                body = self.rfile.read(size)
            if self.headers.get_all("Host") != [self.server.host]:
                return self.reply("Forbidden", 403)
            if self.command == "POST":
                if (self.path != "/command" or self.headers.get_all("Origin") != ["http://" + self.server.host]
                        or self.headers.get("X-Nexus") != self.server.key
                        or self.headers.get_content_type() != "application/json"):
                    return self.reply("Forbidden", 403)
                project = app.command(json.loads(body))
                return self.reply(dict(project=project))
            if self.path in ASSETS:
                file, mime = ASSETS[self.path]
                return self.reply((Path(__file__).parent / "web" / file).read_bytes(), mime=mime)
            if self.path == "/state" or self.path.startswith("/state/"):
                project = "" if self.path == "/state/~" else self.path[7:] or None
                return self.reply(dict(app.view(project), key=self.server.key))
            return self.reply("Unknown route", 404)
        except FileExistsError:
            return self.reply("Project ID already exists.", 409)
        except PermissionError:
            return self.reply("Decision denied. Check the current plan.", 403)
        except (ValueError, KeyError, TypeError, RecursionError):
            return self.reply("Check IDs, dependencies, budget and workflow stage.", 400)
        except (OSError, sqlite3.Error):
            return self.reply("Local store unavailable.", 503)

    do_POST = do_GET


class Server(HTTPServer):
    # Windows otherwise permits two versions to listen on the same port.
    allow_reuse_address = False

    def __init__(self, root, port=8766):
        super().__init__(("127.0.0.1", port), Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.key = secrets.token_urlsafe()
        self.app = Dashboard(root)

    def service_actions(self):
        self.app.tick()


if __name__ == "__main__":
    with Server(".nexus_state/dashboard") as server:
        print(f"Open http://{server.host}/  (Ctrl+C to stop)", flush=True)
        try:
            server.serve_forever(0.15)
        except KeyboardInterrupt:
            pass
