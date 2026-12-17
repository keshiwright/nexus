"""Opt-in Agent Hub v0.2 backend for a trusted EmployeeExecutor."""

import json
import re
from hashlib import sha256
from dataclasses import asdict, dataclass, replace
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from threading import Lock
from time import monotonic, sleep

from .employee_execution import EmployeePolicy, _valid_id
from .models import ExecutionResult, Sandbox, TaskSpec, TaskStatus
from .sanitizer import sanitize
from .workflow_models import ExecutionPolicy


_MODEL = "gpt-6.3-astra"
_TERMINAL = ("completed", "failed", "cancelled")
_IDS = {"session": r"ses_[a-f0-9]{16}", "turn": r"turn_[a-f0-9]{12}", "run": r"run_[a-f0-9]{12}"}
_MAX_BYTES = 8 * 1024 * 1024
_ROUTES = {
    ("POST", 201): (r"/api/sessions", {"session"}),
    ("GET", 200): (rf"/api/sessions/{_IDS['session']}", {"session"}),
    ("POST", 202): (rf"/api/sessions/{_IDS['session']}/turns", {"run_id", "turn_id"}),
    ("POST", 200): (rf"/api/runs/{_IDS['run']}/stop", {"run_id", "status"}),
}


class HubError(Exception):
    """Only local, fixed error codes may cross the transport boundary."""


def _require(condition):
    if not condition:
        raise HubError("invalid_response")


def _id(kind, value):
    _require(type(value) is str and re.fullmatch(_IDS[kind], value))
    return value


def _object(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _usage(usage):
    if usage is None:
        return {}
    _require(type(usage) is dict)
    # Codex summaries synthesize zeros and totals. Only raw counters are evidence.
    if usage.get("source") != "codex turn.completed" or usage.get("raw") is None:
        return {}
    raw = usage["raw"]
    _require(type(raw) is dict)
    counters = {}
    for key in ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_tokens",
                "total_tokens", "cache_read_tokens", "cache_write_tokens"):
        value = raw.get(key)
        if value is not None:
            _require(type(value) is int and value >= 0)
            counters[key] = value
    return counters


def _require_effort(effort: str):
    # No selectable or attested effort on v0.2, even for its hardcoded Medium.
    raise PermissionError("Hub cannot verify requested reasoning effort")


@dataclass(frozen=True)
class HubTurn:
    policy: EmployeePolicy
    session_id: str
    run_id: str
    turn_id: str


class HubAdapter:
    """One host-selected workspace and project, one executor. Never used by default."""

    def __init__(self, directory: Path, *, workspace: str, project: str, port: int, token: str):
        if (type(port) is not int or not 1 <= port <= 65535 or type(token) is not str
                or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token)):
            raise ValueError("Invalid Hub connection configuration")
        if (not _valid_id(workspace) or not _valid_id(project)
                or not isinstance(directory, Path) or not directory.is_dir()):
            raise ValueError("Invalid Hub directory")
        self._directory = str(directory.resolve(strict=True))
        if token in self._directory or token in workspace or token in project:
            raise ValueError("Invalid Hub configuration")
        self._workspace = workspace
        self._project = project
        self._port = port
        self._token = token
        self._lock = Lock()
        self._history: dict[str, list[HubTurn]] = {}
        self._runs: dict[str, HubTurn] = {}
        self._links: dict[str, str] = {}
        self._prompts: dict[str, bytes] = {}
        self._binding_lock = Lock()
        self._verified: set[str] = set()
        self._quarantined: set[str] = set()

    def _http(self, method, path, body, expected, deadline, *, check_binding=None):
        # Direct connection, no proxy lookup, redirect handler or automatic replay.
        route, success_keys = _ROUTES.get((method, expected), (None, None))
        if not route or not re.fullmatch(route, path):
            raise PermissionError("Unauthorized Hub endpoint")
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise HubError("client_timeout")
        host = f"127.0.0.1:{self._port}"
        headers = {"X-Nexus-Token": self._token, "Host": host}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers.update({"Origin": f"http://{host}", "Content-Type": "application/json"})
        conn = HTTPConnection("127.0.0.1", self._port, timeout=min(remaining, 10))
        conn.set_debuglevel(0)
        try:
            conn.request(method, path, payload, headers)
            response = conn.getresponse()
            if 300 <= response.status < 400:
                raise HubError("redirect_rejected")
            if check_binding is None and response.status not in (expected, 401, 403):
                raise HubError("unexpected_http_status")
            _require(response.getheader("Content-Type", "").split(";")[0] == "application/json")
            data = response.read(_MAX_BYTES + 1)
            _require(len(data) <= _MAX_BYTES and response.length in (None, 0))
            if monotonic() >= deadline:
                raise HubError("client_timeout")
            doc = json.loads(data.decode("utf-8"), object_pairs_hook=_object)
            _require(type(doc) is dict)
            # A rejected envelope can still contradict a binding. These checks
            # may revoke authority, never confer it or accept the response.
            if check_binding is not None:
                check_binding(doc)
            if response.status != expected:
                error = doc.get("error")
                denied = {401: ("unauthorized",), 403: ("invalid_host", "invalid_origin",
                          "workspace_not_allowed", "approval_required")}
                if (response.status in denied and set(doc) == {"error"} and type(error) is dict
                        and error.get("code") in denied[response.status]
                        and type(error.get("message")) is str):
                    raise HubError("access_denied")
                raise HubError("unexpected_http_status")
            # Nested turn errors are valid history. The outer envelope is exclusive.
            _require(doc.keys() == success_keys)
            return doc
        except TimeoutError:
            code = "client_timeout"
        except (HTTPException, OSError, ValueError, RecursionError):
            code = "transport_or_json_error"
        finally:
            conn.close()
        raise HubError(code)

    def _session(self, doc, sid, history):
        session = doc.get("session")
        _require(type(session) is dict)
        actual = _id("session", session.get("id"))
        turns = session.get("turns")
        _require((sid is None or sid == actual) and session.get("agent_id") == "astra"
                 and session.get("project") == self._directory and session.get("model") == _MODEL
                 and session.get("variant", False) is None and type(turns) is list
                 and type(session.get("turn_count")) is int
                 and session["turn_count"] == len(turns) == len(history))
        for index, (turn, known) in enumerate(zip(turns, history)):
            _require(type(turn) is dict and turn.get("id") == known.turn_id
                     and turn.get("run_id") == known.run_id
                     and type(turn.get("prompt")) is str
                     and self._digest(turn["prompt"]) == self._prompts[known.run_id]
                     and turn.get("permission_mode") == "read-only")
            if index < len(history) - 1 or known.run_id in self._links:
                _require(turn.get("status") == "completed" and known.run_id in self._links
                         and turn.get("cli_session_id") == self._links[known.run_id])
        status = turns[-1].get("status") if turns else None
        running = status == "running"
        _require((not turns or running or status in _TERMINAL)
                 and type(session.get("cli_session_linked")) is bool
                 and session.get("last_turn_status", False) == status
                 and session.get("lifecycle_status") == ("running" if running else "idle")
                 and session.get("active_run_id", False) == (history[-1].run_id if running else None))
        return session

    @staticmethod
    def _digest(prompt):
        return sha256(prompt.encode("utf-8", "surrogatepass")).digest()

    def _read(self, sid, deadline):
        """Caller holds the binding lock through validation and ownership updates."""
        _id("session", sid)
        _require(sid not in self._quarantined)

        def check_history(doc):
            if "session" in doc:
                try:
                    self._session(doc, sid, self._history[sid])
                except HubError:
                    self._quarantined.add(sid)
                    raise

        doc = self._http("GET", f"/api/sessions/{sid}", None, 200, deadline,
                         check_binding=check_history)
        return doc["session"]

    def _prepare(self, policy, deadline):
        sid = policy.resume_thread_id
        if sid is None:
            body = {"agent_id": "astra", "model": _MODEL, "project": self._directory}
            session = self._session(self._http("POST", "/api/sessions", body, 201, deadline), None, [])
            sid = session["id"]
            _require(sid not in self._history and session.get("cli_session_linked") is False)
            self._history[sid] = []
        else:
            _id("session", sid)
            history = self._history.get(sid)
            if not history:
                raise PermissionError("Unknown Hub session")
            owner = history[0].policy
            if owner.scope != policy.scope or owner.session != policy.session:
                raise PermissionError("Hub session mismatch")
            with self._binding_lock:
                session = self._read(sid, deadline)
            _require(session["cli_session_linked"] and history[-1].run_id in self._links)
        return sid

    def lookup(self, run_id: str) -> HubTurn:
        if type(run_id) is not str or run_id not in self._runs:
            raise PermissionError("Unknown Hub run")
        return self._runs[run_id]

    @property
    def runs(self) -> tuple[HubTurn, ...]:
        return tuple(self._runs.values())

    def cancel(self, run_id: str) -> str:
        run = self.lookup(run_id)
        with self._binding_lock:
            if run_id not in self._verified or run.session_id in self._quarantined:
                raise PermissionError("Unverified Hub run")
            self._verified.remove(run_id)

            def check_run(doc):
                if "run_id" in doc and doc["run_id"] != run_id:
                    self._quarantined.add(run.session_id)
                    raise HubError("invalid_response")

            doc = self._http("POST", f"/api/runs/{run.run_id}/stop", {}, 200, monotonic() + 10,
                             check_binding=check_run)
            _require(doc.get("status") in (*_TERMINAL, "cancelling"))
            return doc["status"]

    def inspect(self, run_id: str) -> ExecutionResult:
        return self._result(self.lookup(run_id), monotonic() + 10)

    def _result(self, run, deadline):
        with self._binding_lock:
            self._verified.discard(run.run_id)
            result = self._read_result(run, deadline)
            if result.status == TaskStatus.RUNNING:
                self._verified.add(run.run_id)
            return result

    def _read_result(self, run, deadline):
        session = self._read(run.session_id, deadline)
        turn = next(t for t in session["turns"] if t["id"] == run.turn_id)
        status = turn.get("status")
        _require(status in (*_TERMINAL, "running") and type(turn.get("output")) is str)
        usage = _usage(turn.get("usage"))
        error = turn.get("error")
        if status == "failed":
            _require(type(error) is dict and type(error.get("code")) is str)
            code = error["code"]
            if code not in ("quota_exhausted", "timeout", "interrupted", "model_unavailable",
                            "cli_failed", "readonly_enforcement_unavailable", "cli_missing"):
                code = "hub_failed"
            state = TaskStatus.TIMED_OUT if code == "timeout" else TaskStatus.FAILED
            return ExecutionResult(state, usage=usage, error=code)
        _require(error is None)
        if status == "running":
            return ExecutionResult(TaskStatus.RUNNING)
        if status == "cancelled":
            return ExecutionResult(TaskStatus.FAILED, usage=usage, error="cancelled")
        message = sanitize(turn["output"].replace(self._token, "[REDACTED]"))
        thread = None
        link = turn.get("cli_session_id")
        if session["cli_session_linked"] and type(link) is str and link:
            _require(self._token not in link)
            _require(all((other.session_id == run.session_id) == (self._links[other.run_id] == link)
                         for other in self.runs if other.run_id in self._links))
            self._links[run.run_id] = link
            thread = run.session_id
        return ExecutionResult(TaskStatus.SUCCEEDED, message=message, thread_id=thread, usage=usage)

    def run(self, spec: TaskSpec, *, on_result=None) -> ExecutionResult:
        raise PermissionError("Hub requires EmployeeExecutor")

    def run_policy(self, prompt: str, policy: ExecutionPolicy, *, task_id="policy-run",
                   on_result=None) -> ExecutionResult:
        if type(policy) is not EmployeePolicy:
            raise PermissionError("Hub requires employee context")
        policy = replace(policy)
        if (policy.sandbox is not Sandbox.READ_ONLY or policy.approve_for_me or policy.ephemeral
                or policy.max_retries or policy.profile != "astra" or policy.workspace != self._workspace
                or policy.scope.project != self._project or policy.scope.task != task_id
                or type(prompt) is not str or len(prompt) > 100_000 or self._token in prompt
                or self._token in json.dumps(asdict(policy))):
            raise PermissionError("Invalid Hub request")
        TaskSpec(prompt, task_id)
        _require_effort(policy.effort)
        with self._lock:
            result = self._execute(prompt, policy)
        if on_result is not None:
            on_result(result)
        return result

    def _execute(self, prompt, policy):
        deadline = monotonic() + policy.timeout_seconds
        stage = "session"
        try:
            sid = self._prepare(policy, deadline)
            stage = "ambiguous_execution"
            body = {"prompt": prompt, "permission_mode": "read-only", "approved": False}
            doc = self._http("POST", f"/api/sessions/{sid}/turns", body, 202, deadline)
            rid = _id("run", doc.get("run_id"))
            tid = _id("turn", doc.get("turn_id"))
            with self._binding_lock:
                conflicts = {r.session_id for r in self.runs if r.run_id == rid or r.turn_id == tid}
                if conflicts:
                    self._quarantined.update(conflicts, (sid,))
                    raise HubError("invalid_response")
                run = HubTurn(policy, sid, rid, tid)
                self._prompts[rid] = self._digest(prompt)
                self._history[sid].append(run)
                self._runs[rid] = run
            stage = "outcome_unknown"
            while True:
                result = self._result(run, deadline)
                if result.status != TaskStatus.RUNNING:
                    return result
                sleep(min(0.25, max(0, deadline - monotonic())))
        except HubError as exc:
            code = str(exc)
            if stage == "ambiguous_execution":
                if code == "access_denied":
                    stage = "rejected"
                elif code == "unexpected_http_status":
                    stage = "outcome_unknown"
            status = TaskStatus.TIMED_OUT if code == "client_timeout" else TaskStatus.FAILED
            return ExecutionResult(status, error=f"{stage}/{code}")
