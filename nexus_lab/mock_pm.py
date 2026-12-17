"""Offline PM. Trusted host owns the state directory, approvals and mock script."""
import argparse
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from uuid import uuid4
from graphlib import TopologicalSorter
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from .employee_execution import ExecutionMetadata, EmployeeExecutor, EmployeeRequest, Grant
from .models import ExecutionResult, TaskStatus, validate_task_id
from .organization import REGISTRY
from .policy import Approval, Scope, authorize_worker
from .qa_gate import evaluate_qa_gate
from .resources import Paused, Request, ResourceManager, Usage, prioritize
from .sanitizer import sanitize, sanitize_data
from .workflow_models import TestRunSummary, WorkflowStage


def _digest(*values):
    return sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _identifier(value):
    if type(value) is not str:
        raise ValueError("Expected identifier")
    validate_task_id(value)
    return value


def _text(value):
    if type(value) is not str or not value.strip() or "\0" in value:
        raise ValueError("Expected nonempty text")
    return sanitize(value)


def _plan(project, objective, tasks):
    _identifier(project)
    if type(tasks) is not list or not tasks:
        raise ValueError("Tasks required")
    graph = {}
    normalized = []
    for task in tasks:
        if (type(task) is not dict or task.keys() - {
                "id", "requirements", "criteria", "dependencies", "priority", "complex"}):
            raise ValueError("Invalid task fields")
        name = _identifier(task.get("id"))
        deps = task.get("dependencies", [])
        priority = task.get("priority", 0)
        complex_task = task.get("complex", False)
        if (name in graph or type(deps) is not list or type(priority) is not int
                or type(complex_task) is not bool):
            raise ValueError("Invalid task or duplicate ID")
        graph[name] = [_identifier(d) for d in deps]
        item = dict(id=name, dependencies=graph[name], priority=priority, complex=complex_task)
        for field in ("requirements", "criteria"):
            values = task.get(field)
            if type(values) is not list or not values:
                raise ValueError("Requirements and criteria required")
            item[field] = [_text(v) for v in values]
        normalized.append(item)
    if any(d not in graph for deps in graph.values() for d in deps):
        raise ValueError("Missing dependency")
    tuple(TopologicalSorter(graph).static_order())
    return dict(project=project, objective=_text(objective), tasks=normalized)


class _Mock:
    def __init__(self, outcome):
        self.outcome = outcome

    def run_policy(self, prompt, policy, *, task_id):
        if self.outcome == "unknown" and policy.scope.action == "read":
            return ExecutionResult(TaskStatus.TIMED_OUT)
        message = "ok"
        if policy.scope.action == "approve":
            verdict = "reject" if self.outcome == "reject" else "approve"
            message = f"{verdict} {policy.scope.target}"
        return ExecutionResult(TaskStatus.SUCCEEDED, message=message,
                               usage={"input": 1, "output": 1})


def _emit(state, kind, **fields):
    events = state["events"]
    events.append(sanitize_data(dict(seq=len(events)+1, mock=True, project=state["plan"]["project"],
                                     event=kind, **fields)))


def _request(state, index, item):
    name = item["id"]
    info = state["tasks"][name]
    action = info["stage"]
    actor = {"plan": "pm-001", "implement": "dev-001", "approve": "qa-001"}[action]
    revision = _digest(state["digest"], name, info["cycle"])
    target = state["digest"] if action == "plan" else revision
    scope = Scope(actor, state["plan"]["project"], name, action, target)
    run = _digest(target, name, action)
    return Request(scope, run, run, 1, 2, 2 if action == "implement" else 0,
                   complex_task=item["complex"], priority=item["priority"], submitted=index)


class _BoundResources(ResourceManager):
    """Check the actual transaction connection, including on cached handles."""

    def __init__(self, pm):
        self._pm = pm
        super().__init__(pm._ledger)

    @contextmanager
    def _transaction(self):
        self._pm._check_paths()
        with super()._transaction() as ledger:
            with closing(sqlite3.connect(self._pm.path.as_uri() + "?mode=ro", uri=True)) as db:
                self._pm._verify_pair(db, ledger)
            yield ledger


class MockPM:
    def __init__(self, directory):
        root = Path(directory).resolve()
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "pm.sqlite"
        self._ledger = root / "resources.sqlite"
        if any(path.is_symlink() for path in (self.path, self._ledger)):
            raise ValueError("Unexpected store link")
        fresh = not self.path.exists() and not self._ledger.exists()
        self._identity = None
        if fresh:
            self.path.touch(exist_ok=False)
            self._ledger.touch(exist_ok=False)
        with self._lock(create=fresh):
            self.resources = _BoundResources(self)
            self.resources.recover()

    @contextmanager
    def _lock(self, *, create=False):
        self._check_paths()
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=15)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if create:
                db.execute("ATTACH DATABASE ? AS ledger", (str(self._ledger),))
                identity = uuid4().hex
                for schema in ("main", "ledger"):
                    db.execute(f"CREATE TABLE {schema}.pm_identity(id TEXT PRIMARY KEY)")
                    db.execute(f"INSERT INTO {schema}.pm_identity VALUES(?)", (identity,))
                db.execute("CREATE TABLE plans(id TEXT PRIMARY KEY, data TEXT)")
                db.execute("CREATE TABLE ledger.pm_projects(id TEXT PRIMARY KEY, digest TEXT)")
                db.commit()
                db.execute("DETACH DATABASE ledger")
                db.execute("BEGIN IMMEDIATE")
            with closing(sqlite3.connect(self._ledger.as_uri() + "?mode=ro", uri=True)) as ledger:
                self._verify_pair(db, ledger)
            yield db

    def _check_paths(self):
        if (not self.path.is_file() or not self._ledger.is_file()
                or self.path.resolve() != self.path or self._ledger.resolve() != self._ledger
                or self.path.samefile(self._ledger)
                or (hasattr(self, "resources") and self.resources.path != self._ledger)):
            raise ValueError("Missing or redirected store")

    def _verify_pair(self, db, ledger):
        try:
            ids = db.execute("SELECT id FROM pm_identity").fetchall()
            peers = list(map(tuple, ledger.execute("SELECT id FROM pm_identity")))
            projects = dict(ledger.execute("SELECT id,digest FROM pm_projects"))
            plans = {key: json.loads(data) for key, data in db.execute("SELECT * FROM plans")}
        except sqlite3.DatabaseError as exc:
            raise ValueError("Unidentified PM stores") from exc
        if (len(ids) != 1 or ids != peers or self._identity not in (None, ids[0][0])
                or projects.keys() != plans.keys() or any(
                    state["plan"]["project"] != key or state["digest"] != projects[key]
                    or _digest(state["plan"]) != projects[key] for key, state in plans.items())):
            raise ValueError("Mismatched PM stores")
        self._identity = ids[0][0]

    def _consistent(self, state):
        """Compare all settled checkpoints with durable charges and QA holds."""
        project = state["plan"]["project"]
        attempts = self.resources.snapshot()["attempts"]
        rows = [a for a in attempts if a["project"] == project]
        settled = [e for e in state["events"] if e["event"] == "settled"]
        if len(rows) != len(settled):
            return False
        with closing(sqlite3.connect(self._ledger.as_uri() + "?mode=ro", uri=True)) as ledger:
            reports = dict(ledger.execute("SELECT id,payload FROM events"))
        # Reports carry no project ID. An orphan cannot safely be attributed.
        keys = {(a["run"], a["attempt"]) for a in attempts}
        if any((run, 1) not in keys or json.loads(payload)[:2] != [run, 1]
               for run, payload in reports.items()):
            return False
        if any(a["attempt"] != 1 or a["run"] != _digest(a["target"], a["task"], a["action"])
               or (a["state"] == "succeeded" and a["run"] not in reports) for a in attempts):
            return False
        usage = asdict(Usage("measured", 1, 1))
        by_run = {(a["run"], a["attempt"]): a for a in rows}
        reviewed = {e["revision"] for e in settled if e["action"] == "approve"}
        for event in settled:
            row = by_run.pop((event["run"], 1), None)
            hold = 2 if event["action"] == "implement" and event["revision"] not in reviewed else 0
            report = [event["run"], 1, "succeeded", usage]
            if (not row or row["qa_hold"] != hold or row["state"] != "succeeded"
                    or reports.get(event["run"]) != json.dumps(report, sort_keys=True, separators=(",", ":"))
                    or event["units"] != 2 or row["charge"] != 2 or row["usage"] != usage
                    or any(type(row["usage"][key]) is not int for key in ("input_tokens", "output_tokens"))
                    or row["actor"] != event["actor"] or row["task"] != event["task"]
                    or row["action"] != event["action"] or row["target"] != event["revision"]
                    or row["session"] != event["run"] or row["effective"] != event["effort"]
                    or row["reserve"] != 2 or row["qa_reserve"] != (2 if row["action"] == "implement" else 0)
                    or row["cycle"] != event["cycle"] or row["requested"] is not None):
                return False
        return True

    def _workflow_matches(self, state):
        """Rebuild checkpoints from settled decisions without executing or settling."""
        plan = state["plan"]
        items = {t["id"]: (i, t) for i, t in enumerate(plan["tasks"])}
        tasks = {name: dict(stage="plan", cycle=0) for name in items}
        rebuilt = dict(plan=plan, digest=state["digest"], tasks=tasks, events=[],
                       script=state["script"], status="planning")
        _emit(rebuilt, "submitted")
        events = state["events"]
        while len(rebuilt["events"]) < len(events):
            index = len(rebuilt["events"])
            event = events[index]
            kind = event["event"]
            if rebuilt["status"] == "awaiting-owner":
                if kind != "owner-approved":
                    return False
                rebuilt.update(status="active", owner_digest=state["digest"])
                _emit(rebuilt, kind, digest=state["digest"])
                continue
            if rebuilt["status"] not in ("planning", "active", "paused"):
                return False
            name = event["task"]
            info = tasks[name]
            i, item = items[name]
            if info["stage"] not in ("plan", "implement", "approve"):
                return False
            if info["stage"] != "plan" and ("owner_digest" not in rebuilt or any(
                    tasks[d]["stage"] != "accepted" for d in item["dependencies"])):
                return False
            if kind == "blocked":
                _emit(rebuilt, kind, task=name, reason=event["reason"])
                rebuilt["status"] = "paused"
                continue
            if kind != "admitted":
                return False
            r = _request(rebuilt, i, item)
            scope = r.scope
            action = scope.action
            rebuilt["status"] = "planning" if action == "plan" else "active"
            fields = dict(task=name, actor=scope.actor, action=action, revision=scope.target,
                          run=r.run, effort=event["effort"])
            _emit(rebuilt, "admitted", **fields)
            cycle = info["cycle"]
            _emit(rebuilt, "settled", **fields, units=2,
                  cycle=cycle if action == "implement" else None)
            outcome = (state["script"] + ["ok"] * 3)[cycle]
            if action == "implement" and outcome == "unknown":
                return False
            message = ("reject " if outcome == "reject" else "approve ") + scope.target
            self._advance(rebuilt, info, scope, outcome, message)
        return json.dumps(rebuilt, sort_keys=True) == json.dumps(state, sort_keys=True)

    def _verified(self, state):
        try:
            return self._consistent(state) and self._workflow_matches(state)
        except (KeyError, TypeError, IndexError, json.JSONDecodeError):
            return False

    @contextmanager
    def _edit(self, project):
        with self._lock() as db:
            row = db.execute("SELECT data FROM plans WHERE id=?", (_identifier(project),)).fetchone()
            if not row:
                raise ValueError("Unknown project")
            state = json.loads(row[0])
            if state["status"] != "uncertain" and not self._verified(state):
                if any(isinstance(t, dict) and t.get("stage") == "approve"
                       and t.get("author") == "qa-001" for t in state["tasks"].values()):
                    raise PermissionError("Invalid review binding")
                state["status"] = "uncertain"
                _emit(state, "uncertain", reason="Ledger checkpoint mismatch")
            yield state
            db.execute("UPDATE plans SET data=? WHERE id=?", (json.dumps(state), project))

    def submit(self, project, objective, tasks, *, script=()):
        plan = _plan(project, objective, tasks)
        if type(script) not in (list, tuple) or len(script) > 3 or any(
                type(x) is not str or x not in ("ok", "reject", "fail-test", "unknown")
                for x in script):
            raise ValueError("Invalid mock script")
        state = dict(plan=plan, digest=_digest(plan), script=list(script), events=[],
                     status="planning", tasks={t["id"]: dict(stage="plan", cycle=0)
                                               for t in plan["tasks"]})
        _emit(state, "submitted")
        with self._lock() as db:
            db.execute("ATTACH DATABASE ? AS ledger", (str(self._ledger),))
            db.execute("INSERT INTO ledger.pm_projects VALUES(?,?)", (project, state["digest"]))
            db.execute("INSERT INTO plans VALUES(?,?)", (project, json.dumps(state)))
        return state["digest"]

    def snapshot(self, project):
        with self._edit(project) as state:
            return state

    def approve(self, project, decision):
        """Trusted owner channel only. Covers all mock revisions of this frozen DAG."""
        with self._edit(project) as state:
            expected = Scope("owner", project, "plan", "approve", state["digest"])
            if (state["status"] != "awaiting-owner" or type(decision) is not Approval
                    or decision.scope != expected or decision.approved is not True
                    or decision.product_owner is not True):
                raise PermissionError("Expected owner approval for this plan")
            state["owner_digest"] = state["digest"]
            state["status"] = "active"
            _emit(state, "owner-approved", digest=state["digest"])

    def run(self, project):
        while self.step(project):
            pass
        return self.snapshot(project)

    def step(self, project):
        with self._edit(project) as state:
            if state["status"] not in ("planning", "active", "paused"):
                return False
            tasks = state["tasks"]
            planning = any(t["stage"] == "plan" for t in tasks.values())
            if not planning and state.get("owner_digest") != _digest(state["plan"]):
                raise PermissionError("Unapproved implementation")
            ready = [_request(state, i, item) for i, item in enumerate(state["plan"]["tasks"])
                     if (tasks[item["id"]]["stage"] == "plan" if planning else
                         tasks[item["id"]]["stage"] != "accepted" and
                         all(tasks[d]["stage"] == "accepted" for d in item["dependencies"]))]
            # Probe ready development in priority order before draining QA holds.
            for r in sorted(prioritize(ready), key=lambda r: r.scope.action == "approve"):
                s = r.scope
                info = tasks[s.task]
                # Only active, owner-approved plans can reach implementation.
                approval = Approval(s, True, True) if s.action == "implement" else None
                try:
                    effort = self.resources.admit(r, approval=approval, author=info.get("author"))
                except Paused as exc:
                    _emit(state, "blocked", task=s.task, reason=str(exc))
                    continue
                state["status"] = "planning" if planning else "active"
                self._dispatch(state, info, r, effort)
                return True
            state["status"] = "paused"
            return False

    def _dispatch(self, state, info, r, effort):
        s = r.scope
        fields = dict(task=s.task, actor=s.actor, action=s.action, revision=s.target, run=r.run)
        _emit(state, "admitted", **fields, effort=effort)
        # Implementation is a read-only simulation. Never enable executor writes.
        action = "read" if s.action == "implement" else s.action
        request = EmployeeRequest(s.actor, s.project, s.task, r.session, r.run, 1, "mock",
                                  REGISTRY[s.actor].profile, action, s.target,
                                  "Mock " + s.action + " " + s.target, effort)
        grant = Grant(r.run, "mock-host", request, 0, 2, info.get("author"))
        outcome = (state["script"] + ["ok"] * 3)[info["cycle"]]
        executor = EmployeeExecutor("mock", _Mock(outcome), lambda: grant, clock=lambda: 1)
        result, meta = executor.execute(request)
        message = "ok"
        if action == "approve":
            message = ("reject " if outcome == "reject" else "approve ") + s.target
        counters = {"input": 1, "output": 1}
        expected = ExecutionMetadata(request.scope, r.session, r.run, 1, request.workspace,
                                     request.profile, effort, False, grant.decision_id,
                                     grant.issuer, TaskStatus.SUCCEEDED, counters)
        valid = (type(result) is ExecutionResult and type(meta) is ExecutionMetadata
                 and meta == expected and result == ExecutionResult(
                     TaskStatus.SUCCEEDED, message=message, usage=counters)
                 and meta.status is result.status is TaskStatus.SUCCEEDED
                 and meta.resumed is False and type(meta.attempt) is type(result.attempts) is int
                 and all(type(data) is dict and all(type(n) is int for n in data.values())
                         for data in (meta.usage, result.usage)))
        if not valid:
            self.resources.settle(r.run, 1, r.run, "uncertain")
        elif self.resources.settle(r.run, 1, r.run, "succeeded", Usage("measured", 1, 1)) is True:
            cycle = info["cycle"] if s.action == "implement" else None
            _emit(state, "settled", **fields, units=2, effort=effort, cycle=cycle)
            if self._consistent(state):
                self._advance(state, info, s, outcome, message)
                if not self._verified(state):
                    raise ValueError("Inconsistent transition; reopen for reconciliation")
                return
            state["events"].pop()
        state["status"] = "uncertain"
        _emit(state, "uncertain", **fields)

    def _advance(self, state, info, s, outcome, message):
        if s.action == "plan":
            info["stage"] = "implement"
            if all(t["stage"] != "plan" for t in state["tasks"].values()):
                state["status"] = "awaiting-owner"
                _emit(state, "awaiting-owner", digest=state["digest"])
        elif s.action == "implement":
            if not authorize_worker(Scope("tests", s.project, s.task, "test", s.target)):
                raise PermissionError("Test worker denied")
            passed = outcome != "fail-test"
            info.update(stage="approve", author=s.actor, revision=s.target,
                        test=dict(revision=s.target, passed=passed))
            _emit(state, "tested", task=s.task, actor="tests", revision=s.target, passed=passed)
        else:
            self._review(state, info, s, message == f"approve {s.target}")

    @staticmethod
    def _review(state, info, scope, approved):
        if (type(approved) is not bool or scope.action != "approve"
                or scope.actor != "qa-001" or scope.actor == info["author"]
                or scope.target != info["revision"] or scope.target != info["test"]["revision"]):
            raise PermissionError("Invalid review binding")
        gate = evaluate_qa_gate(TestRunSummary(info["test"]["passed"]), [],
                                corrective_iterations=info["cycle"], approved=approved)
        info["review"] = dict(actor=scope.actor, revision=scope.target, approved=approved)
        _emit(state, "reviewed", task=scope.task, **info["review"])
        if gate.passed:
            info["stage"] = "accepted"
            _emit(state, "accepted", task=scope.task, revision=scope.target)
            if all(t["stage"] == "accepted" for t in state["tasks"].values()):
                state["status"] = "accepted"
        elif gate.next_stage == WorkflowStage.CORRECTION:
            info.clear()
            info.update(stage="implement", cycle=gate.corrective_iteration)
            _emit(state, "correction", task=scope.task, cycle=info["cycle"])
        else:
            info["stage"] = state["status"] = "escalated"
            _emit(state, "escalated", task=scope.task)


def submit_demo(pm, case, project):
    tasks = [dict(id="base", requirements=["Add greeting"], criteria=["Returns hello"])]
    if case == "F":
        tasks.extend([dict(tasks[0], id="other", priority=1),
                      dict(tasks[0], id="dependent", dependencies=["base"], priority=5)])
    scripts = {"B": ["reject"], "C": ["reject"] * 3, "E": ["unknown"]}
    digest = pm.submit(project, "Mock greeting", tasks, script=scripts.get(case, []))
    pm.resources.budget(project, 2 if case == "D" else 100)
    for task in tasks:
        pm.resources.budget(project, 30, task=task["id"])
    return digest


def demo(case, directory):
    pm = MockPM(directory)
    digest = submit_demo(pm, case, "demo")
    pm.run("demo")
    pm.approve("demo", Approval(Scope("owner", "demo", "plan", "approve", digest), True, True))
    state = pm.run("demo")
    if case == "E":
        pm = MockPM(directory)
        state = pm.run("demo")
    return state


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Offline mock PM and mock usage")
    parser.add_argument("case", choices=list("ABCDEF"))
    with TemporaryDirectory() as directory:
        case = parser.parse_args().case
        result = demo(case, directory)
        for event in result["events"]:
            print(json.dumps(event))
        print(json.dumps(dict(mock=True, restarted=case == "E", status=result["status"])))
