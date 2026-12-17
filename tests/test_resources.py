import json
import multiprocessing
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier

from nexus_lab.policy import Approval, Scope
from nexus_lab.resources import Paused, Request, ResourceManager, Usage, prioritize


def proposal(n, actor="pm-001", action="plan", task="task", project="lab", units=5):
    return Request(Scope(actor, project, task, action, "revision"), f"s{n}", f"r{n}", 1,
                   units, qa_reserve=4 if action == "implement" else 0)


def dev(n):
    return proposal(n, "dev-001", "implement")


def race(fn):
    barrier = Barrier(8)

    def compete(n):
        barrier.wait(timeout=10)
        try:
            return bool(fn(n))
        except Paused:
            return False

    with ThreadPoolExecutor(8) as pool:
        return sum(pool.map(compete, range(8)))


class FakeBackend:
    def __init__(self, manager):
        self.manager = manager

    def execute(self, request, outcome, usage=Usage(), **kwargs):
        self.manager.admit(request, **kwargs)
        self.manager.settle(request.run, request.attempt, "event-" + request.run, outcome, usage)


class Resources(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "ledger.sqlite"
        self.m = ResourceManager(self.path)
        self.fake = FakeBackend(self.m)
        self.m.budget("lab", 100)
        self.m.budget("lab", 100, task="task")

    def rows(self):
        return self.m.snapshot()["attempts"]

    def test_global_across_projects(self):
        for i in range(8):
            self.m.budget(f"p{i}", 10)
            self.m.budget(f"p{i}", 10, task="task")
        self.assertEqual(race(lambda i: self.m.admit(proposal(i, project=f"p{i}"))), 2)
        self.assertEqual(len(self.rows()), 2)

    def test_writer_contention(self):
        def write(i):
            r = proposal(i, "doc-001", "document")
            return self.m.admit(r, approval=Approval(r.scope, True))
        self.assertEqual(race(write), 1)
        self.m.admit(proposal(9))

    def test_task_budget(self):
        self.m.budget("lab", 9, task="task")
        self.assertEqual(race(lambda i: self.m.admit(proposal(i))), 1)

    def test_project_budget(self):
        self.m.budget("lab", 9)
        for i in range(8):
            self.m.budget("lab", 10, task=f"t{i}")
        self.assertEqual(race(lambda i: self.m.admit(proposal(i, task=f"t{i}"))), 1)

    def test_review_hold_and_rollback(self):
        r = dev(1)
        grant = Approval(r.scope, True)
        self.m.budget("lab", 8)
        with self.assertRaises(Paused):
            self.m.admit(r, approval=grant)
        self.m.budget("lab", 9)
        self.m.admit(r, approval=grant)
        with self.assertRaises(Paused):
            self.m.admit(proposal(2))
        self.m.settle("r1", 1, "end", "succeeded")
        qa = proposal(3, "qa-001", "review")
        with self.assertRaises(Paused):
            self.m.admit(qa)
        self.assertEqual(self.rows()[0]["qa_hold"], 4)
        self.m.admit(replace(qa, reserve=4))
        self.assertEqual(self.rows()[0]["qa_hold"], 0)

    def test_qa_slot_survives_restart(self):
        self.fake.execute(dev(1), "succeeded", approval=Approval(dev(1).scope, True))
        other = ResourceManager(self.path)
        other.admit(proposal(2))
        with self.assertRaises(Paused):
            other.admit(proposal(3))
        other.admit(proposal(4, "qa-001", "review"))

    def test_event_race_and_conflicts(self):
        self.m.admit(proposal(1))
        usage = Usage("measured", 8, 2, 5, 1)
        self.assertEqual(race(lambda i: self.m.settle("r1", 1, "event", "failed", usage)), 1)
        self.assertFalse(self.m.settle("r1", 1, "copy", "failed", usage))
        self.assertEqual(self.rows()[0]["charge"], 10)
        self.m.admit(proposal(2))
        with self.assertRaises(ValueError):
            self.m.settle("r2", 1, "event", "failed", usage)
        with self.assertRaises(ValueError):
            self.m.settle("r1", 1, "conflict", "cancelled")
        self.m.settle("r2", 1, "conflict", "cancelled")

    def test_crash(self):
        self.m.admit(proposal(1))
        self.m.checkpoint("r1", 1, "evidence-1")
        other = ResourceManager(self.path)
        for _ in range(2):
            self.assertEqual(other.recover(), [("r1", 1)])
        self.assertEqual(self.rows()[0]["checkpoint"], "evidence-1")
        with self.assertRaises(Paused):
            other.admit(proposal(2))
        other.settle("r1", 1, "resolved", "cancelled", Usage("measured", 0, 0))
        self.assertEqual(self.rows()[0]["charge"], 0)
        with self.assertRaises(ValueError):
            other.admit(proposal(1))
        other.admit(proposal(2))

    def test_uncertainty(self):
        self.fake.execute(dev(1), "uncertain", approval=Approval(dev(1).scope, True))
        self.assertEqual(self.rows()[0]["qa_hold"], 4)
        with self.assertRaises(Paused):
            self.m.admit(proposal(2))
        self.m.settle("r1", 1, "proof", "failed")
        self.assertEqual(self.rows()[0]["qa_hold"], 0)
        self.m.admit(proposal(2))

    def test_unknown_and_partial(self):
        self.assertIsNone(self.m.snapshot()["quota"])
        self.fake.execute(proposal(1), "cancelled")
        self.fake.execute(proposal(2), "failed", Usage("estimated", 0, None, 0, 8))
        a, b = self.rows()
        self.assertEqual(a["usage"]["kind"], "unknown")
        self.assertEqual(a["charge"], 5)
        self.assertEqual(b["charge"], 8)
        self.assertEqual(b["usage"]["cached_tokens"], 0)
        self.assertIsNone(b["usage"]["output_tokens"])
        json.dumps(self.m.snapshot(), allow_nan=False)

    def test_quota(self):
        self.m.observe("exhausted", observed=0, reset=10)
        self.m.observe("unknown", observed=1)
        with self.assertRaises(Paused):
            self.m.admit(proposal(1))
        with self.assertRaises(ValueError):
            self.m.observe("available", observed=0)
        self.m.observe("available", observed=11)
        self.assertIsNone(self.m.snapshot()["quota"]["reset"])
        self.m.admit(proposal(1))

    def test_bad_telemetry(self):
        for bad in [True, False, -1, 1.0, "0", [], {}, float("nan"), float("inf"), 2**63]:
            for field in ("input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens"):
                with self.assertRaises(ValueError):
                    Usage("measured", **{field: bad})
            with self.assertRaises(ValueError):
                self.m.observe("available", observed=bad)
            with self.assertRaises(ValueError):
                self.m.budget("lab", bad)
        with self.assertRaises(ValueError):
            Usage("unknown", 0)
        with self.assertRaises(ValueError):
            Usage("measured", 2, 3, 3)

    def test_corrective_cycles(self):
        grant = Approval(dev(1).scope, True)
        for n in range(3):
            self.fake.execute(dev(n), "failed", approval=grant)
        scope = Scope("budget", "lab", "task", "override-budget", "cycle-3")
        for bad in [None, Approval(scope, True), Approval(scope, True, 1), grant]:
            with self.assertRaises(Paused):
                self.m.admit(dev(3), approval=grant, cycle_approval=bad)
        owner = Approval(scope, True, True)
        self.fake.execute(dev(3), "failed", approval=grant, cycle_approval=owner)
        with self.assertRaises(Paused):
            self.m.admit(dev(4), approval=grant, cycle_approval=owner)

    def test_effort_and_access(self):
        for r in (dev(1), replace(proposal(2), requested="high"),
                  replace(proposal(3, "doc-001", "read"), complex_task=True),
                  proposal(4, "scheduler", "schedule")):
            with self.assertRaises(PermissionError):
                self.m.admit(r)
        for i, level in enumerate(("high", "fast", "ultrafast")):
            with self.assertRaises(PermissionError):
                self.m.admit(replace(dev(i), requested=level), approval=Approval(dev(i).scope, True, True))
        self.assertEqual(self.m.admit(replace(proposal(5), complex_task=True)), "medium")
        self.assertEqual(self.m.admit(replace(proposal(6, "tech-001", "design"), requested="low")), "medium")
        self.assertEqual([a["requested"] for a in self.rows()], [None, "low"])

    def test_order(self):
        a, b, c = proposal(1), replace(proposal(2), priority=1), replace(proposal(3), submitted=1)
        self.assertEqual(prioritize([c, b, a]), [b, a, c])

    def test_unknown_resolution_keeps_evidence_and_hold(self):
        self.fake.execute(proposal(1), "uncertain", Usage("measured", 12, 0))
        self.m.settle("r1", 1, "proof", "failed")
        row, = self.rows()
        self.assertEqual(row["usage"]["input_tokens"], 12)
        self.assertEqual(row["charge"], 12)
        self.m.budget("lab", 16)
        with self.assertRaises(Paused):
            self.m.admit(proposal(2))

    def test_unstamped_exhaustion_cannot_lose_ordering(self):
        self.m.observe("available", observed=10)
        self.m.observe("exhausted")
        self.assertIsNone(self.m.snapshot()["quota"]["observed"])
        with self.assertRaises(ValueError):
            self.m.observe("available", observed=9)
        with self.assertRaises(Paused):
            self.m.admit(proposal(1))

    def test_session_binding_and_run_identity(self):
        self.fake.execute(proposal(1), "succeeded")
        with self.assertRaises(PermissionError):
            self.m.admit(replace(proposal(2, "qa-001", "read"), session="s1"))
        with self.assertRaises(ValueError):
            self.m.admit(replace(proposal(2), run="r1"))

    def test_settlement_competes_with_admission(self):
        self.m.budget("lab", 5)
        self.m.admit(proposal(0))

        def compete(n):
            if n % 2:
                return self.m.settle("r0", 1, "done", "succeeded", Usage("measured", 0, 0))
            return self.m.admit(proposal(n + 1))

        race(compete)
        self.assertEqual(self.rows()[0]["state"], "succeeded")
        self.assertLessEqual(sum(a["charge"] for a in self.rows()), 5)

    def test_recovered_partial_terminal_denies_next_admission(self):
        self.fake.execute(proposal(1), "uncertain", Usage("measured", 98))
        db = ResourceManager(self.path)
        self.assertEqual(db.recover(), [("r1", 1)])
        final = Usage("measured", None, 3)
        db.settle("r1", 1, "done", "succeeded", final)
        self.assertFalse(db.settle("r1", 1, "done", "succeeded", final))
        self.assertFalse(db.settle("r1", 1, "copy", "succeeded", final))
        self.assertEqual(self.rows()[0]["charge"], 101)
        with self.assertRaises(Paused):
            db.admit(proposal(2))

    def test_disjoint_uncertain_bounds(self):
        self.fake.execute(proposal(1), "uncertain", Usage("measured", 60))
        self.m.settle("r1", 1, "out", "uncertain", Usage("measured", None, 50))
        self.assertEqual(self.rows()[0]["charge"], 110)
        self.m.settle("r1", 1, "done", "failed")
        self.assertEqual(self.rows()[0]["charge"], 110)
        with self.assertRaises(Paused):
            self.m.admit(proposal(2))

    def test_reordered_contradictions_and_subsets(self):
        reports = [Usage("measured", 6, 2), Usage("measured", None, 7),
                   Usage("measured", cached_tokens=9, reasoning_tokens=3)]
        for n, sequence in enumerate((reports, reports[::-1])):
            self.m.admit(proposal(n))
            run = f"r{n}"
            for i, report in enumerate(sequence + sequence):
                self.m.settle(run, 1, f"e{n}-{i}", "uncertain", report)
            self.assertEqual(self.rows()[n]["charge"], 16)
            self.m.settle(run, 1, f"end{n}", "cancelled", Usage("measured", 0, 4))
            row = self.rows()[n]
            self.assertEqual(row["charge"], 16)
            self.assertEqual(row["usage"], dict(kind="measured", input_tokens=9,
                             output_tokens=7, cached_tokens=9, reasoning_tokens=3))

    def test_only_consistent_measured_totals_release_unused_hold(self):
        for n, (report, expected) in enumerate([
            (Usage("estimated", 2, 1), 5), (Usage("measured", 1, 1), 5),
            (Usage("measured", None, 1), 5), (Usage("measured", 2, 1), 3)
        ]):
            self.fake.execute(proposal(n), "uncertain", Usage("estimated", 2))
            self.m.settle(f"r{n}", 1, f"end{n}", "failed", report)
            self.assertEqual(self.rows()[n]["charge"], expected)

    def test_process_contention(self):
        ctx = multiprocessing.get_context("spawn")
        gate = ctx.Barrier(2)
        self.m.admit(proposal(1))
        workers = [ctx.Process(target=_report, args=(self.path, gate, n)) for n in range(2)]
        for worker in workers:
            worker.start()
        try:
            for worker in workers:
                worker.join(20)
                self.assertEqual(worker.exitcode, 0)
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.kill()
                worker.join()
        self.assertEqual(self.rows()[0]["charge"], 110)

    def test_killed_before_commit(self):
        self.fake.execute(proposal(1), "uncertain", Usage("measured", 98))
        ctx = multiprocessing.get_context("spawn")
        ready = ctx.Event()
        worker = ctx.Process(target=_interrupt_settlement, args=(self.path, ready))
        worker.start()
        try:
            self.assertTrue(ready.wait(15))
        finally:
            if worker.is_alive():
                worker.kill()
            worker.join(10)
        self.assertIsNotNone(worker.exitcode)
        db = ResourceManager(self.path)
        self.assertEqual(db.recover(), [("r1", 1)])
        self.assertEqual(self.rows()[0]["charge"], 98)
        self.assertTrue(db.settle("r1", 1, "end", "failed", Usage("measured", None, 3)))
        self.assertEqual(self.rows()[0]["charge"], 101)


def _report(path, gate, n):
    db = ResourceManager(path)
    gate.wait(timeout=15)
    report = Usage("measured", 60) if n else Usage("measured", None, 50)
    db.settle("r1", 1, f"part{n}", "uncertain", report)


def _interrupt_settlement(path, ready):
    class Interrupted(ResourceManager):
        @contextmanager
        def _transaction(self):
            with super()._transaction() as db:
                yield db
                ready.set()
                time.sleep(60)

    Interrupted(path).settle("r1", 1, "end", "failed", Usage("measured", None, 3))
