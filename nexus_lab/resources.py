"""Offline resource admission and usage accounting for one shared Astra pool."""

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from .organization import EFFORTS, REGISTRY, ROLES, Employee
from .policy import LIMITS, Scope, _valid_scope, authorize_employee, authorize_worker
from .employee_execution import _valid_id


class Paused(RuntimeError):
    """No dispatch permission. Recheck after the blocking condition changes."""


def _count(value, minimum=0):
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError("Invalid integer")
    return value


def _ids(*values):
    if not all(map(_valid_id, values)):
        raise ValueError("Invalid identifier")


def _json(data):
    return json.dumps(data, allow_nan=False, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class Request:
    scope: Scope
    session: str
    run: str
    attempt: int
    reserve: int
    qa_reserve: int = 0
    requested: str | None = None
    complex_task: bool = False
    priority: int = 0
    submitted: int = 0

    def __post_init__(self):
        if not _valid_scope(self.scope) or type(self.complex_task) is not bool:
            raise ValueError("Invalid proposal")
        _ids(*asdict(self.scope).values(), self.session, self.run)
        _count(self.attempt, 1)
        _count(self.reserve, 1)
        _count(self.qa_reserve)
        _count(self.submitted)
        if type(self.priority) is not int:
            raise ValueError("Invalid priority")
        if (self.scope.action == "implement") != bool(self.qa_reserve):
            raise ValueError("Only implementation requires a QA hold")


def prioritize(ready):
    return sorted(ready, key=lambda r: (
        -r.priority, r.submitted, r.scope.task, r.scope.project, r.run, r.attempt
    ))


@dataclass(frozen=True, slots=True)
class Usage:
    kind: str = "unknown"
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    reasoning_tokens: int | None = None

    def __post_init__(self):
        if type(self.kind) is not str or self.kind not in ("unknown", "estimated", "measured"):
            raise ValueError("Invalid usage source")
        for total, subset in ((self.input_tokens, self.cached_tokens),
                              (self.output_tokens, self.reasoning_tokens)):
            if subset is not None:
                _count(subset)
            if total is not None:
                _count(total)
            if subset is not None and total is not None and subset > total:
                raise ValueError("Subset exceeds parent")
        fields = (self.input_tokens, self.output_tokens, self.cached_tokens, self.reasoning_tokens)
        if (self.kind == "unknown") != all(v is None for v in fields):
            raise ValueError("Usage source contradicts counters")

    def charge(self, hold):
        inputs = self.input_tokens if self.input_tokens is not None else self.cached_tokens
        outputs = self.output_tokens if self.output_tokens is not None else self.reasoning_tokens
        known = (inputs or 0) + (outputs or 0)
        if self.input_tokens is None or self.output_tokens is None:
            return max(hold, known)
        return known

    def reconcile(self, previous, held, outcome):
        """Merge cumulative lower bounds. Only unused reservation can be released."""
        def highest(a, b):
            if a is None or b is None:
                return b if a is None else a
            return max(a, b)

        def bounds(total, subset, old_total, old_subset):
            total = highest(total, old_total)
            subset = highest(subset, old_subset)
            # A newer subset can prove an older parent was incomplete.
            if total is not None:
                total = highest(total, subset)
            return total, subset

        inputs, cached = bounds(self.input_tokens, self.cached_tokens,
                                previous.input_tokens, previous.cached_tokens)
        outputs, reasoning = bounds(self.output_tokens, self.reasoning_tokens,
                                   previous.output_tokens, previous.reasoning_tokens)
        complete = (self.kind == "measured" and self.input_tokens is not None
                    and self.output_tokens is not None and self.input_tokens == inputs
                    and self.output_tokens == outputs
                    and self.cached_tokens in (None, cached)
                    and self.reasoning_tokens in (None, reasoning))
        kind = previous.kind if self.kind == "unknown" else self.kind
        if previous.kind == "estimated" and not (complete and self.cached_tokens == cached
                                                 and self.reasoning_tokens == reasoning):
            kind = "estimated"
        merged = Usage(kind, inputs, outputs, cached, reasoning)
        known = merged.charge(held)
        if outcome == "uncertain" or not complete:
            known = max(held, known)
        return merged, known


_SCHEMA = """
CREATE TABLE IF NOT EXISTS budgets(
    project TEXT, task TEXT, amount INTEGER NOT NULL, PRIMARY KEY(project,task));
CREATE TABLE IF NOT EXISTS attempts(
    run TEXT, attempt INTEGER, project TEXT, task TEXT, actor TEXT, session TEXT,
    action TEXT, target TEXT, requested TEXT, effective TEXT, cycle INTEGER,
    reserve INTEGER, qa_reserve INTEGER, qa_hold INTEGER, charge TEXT,
    state TEXT, checkpoint TEXT, usage TEXT, PRIMARY KEY(run,attempt));
CREATE TABLE IF NOT EXISTS events(
    id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pool(
    id INTEGER PRIMARY KEY, status TEXT, observed INTEGER, reset INTEGER, blocked INTEGER, watermark INTEGER);
"""


class ResourceManager:
    def __init__(self, path):
        self.path = Path(path).resolve()
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def budget(self, project, units, *, task=None):
        _ids(project)
        if task is not None:
            _ids(task)
        with self._transaction() as db:
            db.execute("INSERT OR REPLACE INTO budgets VALUES(?,?,?)",
                       (project, task or "", _count(units)))

    def observe(self, status, *, observed=None, reset=None):
        if type(status) is not str or status not in ("available", "unknown", "exhausted"):
            raise ValueError("Invalid quota status")
        for timestamp in (observed, reset):
            if timestamp is not None:
                _count(timestamp)
        with self._transaction() as db:
            old = db.execute("SELECT * FROM pool").fetchone()
            watermark = old["watermark"] if old else None
            if old and (status, observed, reset) == tuple(old)[1:4]:
                return
            if watermark is not None:
                if observed is not None and observed < watermark:
                    raise ValueError("Stale quota report")
                if status != "exhausted" and (observed is None or observed == watermark):
                    raise ValueError("Unordered quota report")
            if observed is not None:
                watermark = observed
            blocked = status == "exhausted" or bool(old and old["blocked"] and status == "unknown")
            db.execute("INSERT OR REPLACE INTO pool VALUES(1,?,?,?,?,?)",
                       (status, observed, reset, blocked, watermark))

    def snapshot(self):
        with self._transaction() as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM attempts ORDER BY run,attempt")]
            for row in rows:
                row["charge"] = int(row["charge"])
                if row["usage"] is not None:
                    row["usage"] = json.loads(row["usage"])
            pool = db.execute("SELECT status,observed,reset,blocked FROM pool").fetchone()
            return {"attempts": rows, "quota": dict(pool) if pool else None,
                    "budgets": [dict(r) for r in db.execute("SELECT * FROM budgets ORDER BY project,task")]}

    def recover(self):
        """Exclusive startup barrier. Return outstanding attempts for reconciliation."""
        with self._transaction() as db:
            db.execute("UPDATE attempts SET state='uncertain' WHERE state='admitted'")
            return [tuple(r) for r in db.execute(
                "SELECT run,attempt FROM attempts WHERE state='uncertain' ORDER BY run,attempt")]

    def checkpoint(self, run, attempt, reference):
        _ids(run, reference)
        with self._transaction() as db:
            if not db.execute("""UPDATE attempts SET checkpoint=? WHERE run=? AND attempt=?
                                 AND state='admitted'""", (reference, run, _count(attempt, 1))).rowcount:
                raise ValueError("Attempt is not active")


    def admit(self, request, *, approval=None, author=None, cycle_approval=None, conversation=False):
        """Return effective effort only for a newly committed admission."""
        if type(request) is not Request:
            raise ValueError("Expected Request")
        r = request
        s = r.scope
        employee = REGISTRY.get(s.actor)
        if not isinstance(employee, Employee):
            raise PermissionError("Employee required")
        role = ROLES[employee.role]
        if r.requested is not None and (type(r.requested) is not str or r.requested not in EFFORTS):
            raise PermissionError("Unsupported effort")
        effort = "medium" if r.complex_task or role.default_effort == "medium" else (
            r.requested or "low")
        if conversation:
            if s.action != "read" or r.complex_task or r.requested != "low":
                raise PermissionError("Only low effort conversation reads")
            effort = "low"
        if not authorize_employee(s, effort=effort, approval=approval, author=author):
            raise PermissionError("Employee policy denied")
        key = (s.project, s.task)
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM pool WHERE blocked").fetchone():
                raise Paused("Quota exhausted")
            history = db.execute("SELECT * FROM attempts").fetchall()
            active = [a for a in history if a["state"] in ("admitted", "uncertain")]
            if conversation and any(a["state"] == "uncertain" for a in active):
                raise Paused("Reconcile conversation pool first")
            project = [a for a in history if a["project"] == s.project]
            task = [a for a in project if a["task"] == s.task]
            for a in history:
                same = (a["project"], a["task"], a["actor"]) == (*key, s.actor)
                if a["session"] == r.session and not same:
                    raise PermissionError("Session belongs to another employee or task")
                if a["run"] == r.run and (not same or a["attempt"] >= r.attempt or
                                          (a["action"], a["target"]) != (s.action, s.target)):
                    raise ValueError("Duplicate or inconsistent run")
            writers = ("implement", "document", "sensitive")
            for a in active:
                if a["run"] == r.run or a["session"] == r.session:
                    raise Paused("Session or run busy")
                if a["project"] == s.project:
                    if a["state"] == "uncertain":
                        raise Paused("Reconcile project first")
                    if s.action in writers and a["action"] in writers:
                        raise Paused("Writer busy")

            implementations = [a for a in task if a["action"] == "implement"]
            cycle = None
            if s.action == "implement":
                cycle = len(implementations)
                if cycle > 2:
                    override = Scope("budget", *key, "override-budget", f"cycle-{cycle}")
                    if not authorize_worker(override, approval=cycle_approval):
                        raise Paused("Owner approval required for this cycle")
                if any(a["qa_hold"] for a in implementations) or any(
                    a["actor"] == "qa-001" and a["action"] in ("review", "approve")
                    for a in active if a["project"] == s.project and a["task"] == s.task
                ):
                    raise Paused("Independent review pending")

            # Transfer a matching review hold, never borrow another task's capacity.
            credit = 0
            if employee.role == "qa" and s.action in ("review", "approve"):
                if any(a["qa_hold"] and a["target"] != s.target for a in implementations):
                    raise Paused("Review target does not match pending work")
                for a in implementations:
                    if a["target"] == s.target and a["qa_hold"]:
                        if a["state"] != "succeeded" or (s.action == "approve" and author != a["actor"]):
                            raise Paused("Review requires completed work and correct author")
                        credit = a["qa_hold"]
                        db.execute("UPDATE attempts SET qa_hold=0 WHERE run=? AND attempt=?",
                                   (a["run"], a["attempt"]))
                        break
            slots = len(active) + sum(bool(a["qa_hold"]) for a in history)
            if slots + 1 + bool(r.qa_reserve) - bool(credit) > LIMITS.max_ai_executions:
                raise Paused("No free slot")
            for name, rows in (("", project), (s.task, task)):
                limit = db.execute("SELECT amount FROM budgets WHERE project=? AND task=?",
                                   (s.project, name)).fetchone()
                used = sum(int(a["charge"]) + a["qa_hold"] for a in rows)
                if not limit or used + r.reserve + r.qa_reserve - credit > limit[0]:
                    raise Paused("Missing or insufficient budget")
            db.execute("""INSERT INTO attempts
                (run,attempt,project,task,actor,session,action,target,requested,effective,
                 cycle,reserve,qa_reserve,qa_hold,charge,state)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'admitted')""",
                       (r.run, r.attempt, *key, s.actor, r.session, s.action, s.target,
                        r.requested, effort, cycle, r.reserve, r.qa_reserve, r.qa_reserve,
                        str(r.reserve)))
        return effort

    def settle(self, run, attempt, event, outcome, usage=Usage()):
        _ids(run, event)
        key = (run, _count(attempt, 1))
        if type(outcome) is not str or outcome not in ("uncertain", "succeeded", "failed", "cancelled"):
            raise ValueError("Invalid outcome")
        if type(usage) is not Usage:
            raise ValueError("Expected Usage")
        payload = _json([*key, outcome, asdict(usage)])
        with self._transaction() as db:
            prior = db.execute("SELECT payload FROM events WHERE id=?", (event,)).fetchone()
            if prior:
                if prior[0] != payload:
                    raise ValueError("Conflicting event")
                return False
            row = db.execute("SELECT * FROM attempts WHERE run=? AND attempt=?", key).fetchone()
            if not row:
                raise ValueError("Unknown attempt")
            db.execute("INSERT INTO events VALUES(?,?)", (event, payload))
            previous = Usage(**json.loads(row["usage"])) if row["usage"] else Usage()
            merged, charge = usage.reconcile(previous, int(row["charge"]), outcome)
            encoded = _json(asdict(merged))
            if row["state"] == outcome and row["usage"] == encoded:
                return False
            if row["state"] not in ("admitted", "uncertain"):
                raise ValueError("Already settled")
            qa = 0 if outcome in ("failed", "cancelled") else row["qa_hold"]
            db.execute("""UPDATE attempts SET state=?,usage=?,charge=?,qa_hold=?
                          WHERE run=? AND attempt=?""", (outcome, encoded, str(charge), qa, *key))
            return True
