import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import chdir, closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from nexus_lab.mock_pm import MockPM, demo, EmployeeExecutor, Approval, Scope


class PMTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = directory.name
        self.pm = MockPM(self.root)
        self.task = dict(id="a", requirements=["owner-approved"], criteria=["ok"], complex=True)

    def prepare(self, script=()):
        digest = self.pm.submit("lab", "owner-approved", [self.task], script=script)
        self.pm.resources.budget("lab", 50)
        self.pm.resources.budget("lab", 50, task="a")
        self.pm.run("lab")
        return Approval(Scope("owner", "lab", "plan", "approve", digest), True, True)

    def test_invalid_graph_and_injected_fields(self):
        t = self.task
        for tasks in ([t, t], [dict(t, dependencies=["a"])], [dict(t, dependencies=["b"])],
                      [dict(t, priority=True)], [dict(t, criteria=[])], [dict(t, approved=True)]):
            with self.assertRaises(ValueError):
                self.pm.submit("p", "goal", tasks)

    def test_owner_channel_and_quota(self):
        decision = self.prepare()
        for bad in (replace(decision, product_owner=False), replace(decision, approved=False),
                    replace(decision, scope=replace(decision.scope, target="other"))):
            with self.assertRaises(PermissionError):
                self.pm.approve("lab", bad)
        self.assertEqual(self.pm.run("lab")["status"], "awaiting-owner")
        self.pm.approve("lab", decision)
        self.pm.resources.observe("exhausted")
        with patch.object(EmployeeExecutor, "execute", side_effect=AssertionError):
            self.assertEqual(self.pm.run("lab")["status"], "paused")
        self.pm.resources.observe("available")
        state = MockPM(self.root).run("lab")
        self.assertEqual(state["status"], "accepted")
        rows = self.pm.resources.snapshot()["attempts"]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(a["effective"] == "medium" and a["charge"] == 2
                            and not a["qa_hold"] for a in rows))

    def test_test_failure_invalidates_evidence(self):
        self.pm.approve("lab", self.prepare(["fail-test"]))
        self.pm.step("lab")
        self.pm.step("lab")
        self.assertEqual(self.pm.snapshot("lab")["tasks"]["a"], dict(stage="implement", cycle=1))
        state = MockPM(self.root).run("lab")
        self.assertEqual(state["status"], "accepted")
        revisions = [e["revision"] for e in state["events"] if e["event"] == "tested"]
        self.assertEqual(len(set(revisions)), 2)
        self.assertEqual(state["tasks"]["a"]["review"]["revision"], revisions[-1])

    def test_bad_review_metadata(self):
        self.pm.approve("lab", self.prepare())
        self.pm.step("lab")
        execute = EmployeeExecutor.execute

        def stale(executor, request):
            result, meta = execute(executor, request)
            return result, replace(meta, scope=replace(meta.scope, target="old"))

        with patch.object(EmployeeExecutor, "execute", stale):
            self.assertEqual(self.pm.run("lab")["status"], "uncertain")

    def test_stale_verdict_with_current_metadata(self):
        self.pm.approve("lab", self.prepare())
        self.pm.step("lab")
        execute = EmployeeExecutor.execute

        def forged(executor, request):
            result, meta = execute(executor, request)
            return replace(result, message="approve old"), meta

        with patch.object(EmployeeExecutor, "execute", forged):
            self.assertEqual(self.pm.run("lab")["status"], "uncertain")

    def test_admission_before_every_dispatch(self):
        execute = EmployeeExecutor.execute
        calls = []

        def check(executor, request):
            rows = self.pm.resources.snapshot()["attempts"]
            active = [a for a in rows if a["state"] == "admitted"]
            self.assertEqual([a["run"] for a in active], [request.run])
            self.assertEqual(active[0]["actor"], request.employee_id)
            calls.append(request.action)
            return execute(executor, request)

        with patch.object(EmployeeExecutor, "execute", check):
            self.pm.approve("lab", self.prepare(["reject"]))
            self.pm.run("lab")
        self.assertEqual(calls, ["plan", "read", "approve", "read", "approve"])

    def test_self_review(self):
        self.pm.approve("lab", self.prepare())
        self.pm.step("lab")
        with self.pm._edit("lab") as state:
            state["tasks"]["a"]["author"] = "qa-001"
        with self.assertRaises(PermissionError):
            self.pm.run("lab")

    def test_restart_after_dispatch_exception(self):
        self.pm.approve("lab", self.prepare())
        with patch.object(EmployeeExecutor, "execute", side_effect=TimeoutError) as call:
            with self.assertRaises(TimeoutError):
                self.pm.step("lab")
            self.assertEqual(MockPM(self.root).run("lab")["status"], "uncertain")
            self.assertEqual(call.call_count, 1)

    def test_restart_after_settlement_before_checkpoint(self):
        self.pm.approve("lab", self.prepare())
        self.pm.step("lab")
        with patch.object(MockPM, "_review", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.pm.step("lab")
        with patch.object(EmployeeExecutor, "execute", side_effect=AssertionError):
            self.assertEqual(MockPM(self.root).run("lab")["status"], "uncertain")

    def test_scenarios(self):
        for case, status in zip("ABCDEF", ["accepted", "accepted", "escalated", "paused",
                                            "uncertain", "accepted"]):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as root:
                state = demo(case, root)
                self.assertEqual(state["status"], status)
                events = state["events"]
                self.assertTrue(all(e["mock"] and e["seq"] == i
                                    for i, e in enumerate(events, 1)))
                self.assertNotIn("greeting", json.dumps(events))
                reviews = [e for e in events if e["event"] == "reviewed"]
                self.assertEqual(len(reviews), dict(A=1, B=2, C=3, D=0, E=0, F=3)[case])
                if case == "E":
                    self.assertEqual(len(MockPM(root).resources.snapshot()["attempts"]), 2)
                if case == "F":
                    self.assertTrue(any(e.get("reason") == "No free slot" for e in events))
                    self.assertEqual([e["task"] for e in events if e["event"] == "accepted"],
                                     ["other", "base", "dependent"])


class IntegrityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / "one"
        self.pm = MockPM(self.path)
        digest = self.pm.submit("p", "goal", [dict(id="a", requirements=["x"], criteria=["y"])])
        self.pm.resources.budget("p", 100)
        self.pm.resources.budget("p", 100, task="a")
        self.pm.run("p")
        self.pm.approve("p", Approval(Scope("owner", "p", "plan", "approve", digest), True, True))
        self.pm.step("p")

    def test_cwd(self):
        with chdir(self.root):
            pm = MockPM("one")
        self.assertEqual(pm.path, self.path / "pm.sqlite")
        self.assertEqual(pm.run("p")["status"], "accepted")

    def test_swap(self):
        other = MockPM(self.root / "two")
        os.replace(other.resources.path, self.pm.resources.path)
        before = self.pm.resources.path.read_bytes(), self.pm.path.read_bytes()
        with self.assertRaises(ValueError):
            MockPM(self.path)
        with self.assertRaises(ValueError):
            self.pm.run("p")
        self.assertEqual(before, (self.pm.resources.path.read_bytes(), self.pm.path.read_bytes()))

    def test_project_identity(self):
        with closing(sqlite3.connect(self.pm.resources.path)) as db, db:
            db.execute("UPDATE pm_projects SET digest='wrong'")
        with self.assertRaises(ValueError):
            MockPM(self.path)

    def test_missing_peer(self):
        self.pm.resources.path.rename(self.root / "saved")
        with self.assertRaises(ValueError):
            MockPM(self.path)
        self.assertFalse(self.pm.resources.path.exists())

    def test_contradictory_qa(self):
        execute = EmployeeExecutor.execute

        def forged(executor, request):
            result, meta = execute(executor, request)
            return result, replace(meta, issuer="other", profile="wrong", workspace="wrong",
                                   usage={"input": 0, "output": 0})

        with patch.object(EmployeeExecutor, "execute", forged):
            self.assertEqual(self.pm.run("p")["status"], "uncertain")

    def test_false_settlement(self):
        with patch.object(self.pm.resources, "settle", return_value=False):
            self.assertEqual(self.pm.run("p")["status"], "uncertain")
        self.assertEqual(MockPM(self.path).run("p")["status"], "uncertain")

    def test_success_claim_with_uncertain_row(self):
        settle = self.pm.resources.settle

        def uncertain(run, attempt, event, outcome, usage):
            return settle(run, attempt, event, "uncertain", usage)

        with patch.object(self.pm.resources, "settle", uncertain):
            state = self.pm.run("p")
        self.assertEqual(state["status"], "uncertain")
        self.assertNotIn("review", state["tasks"]["a"])
        self.assertEqual(MockPM(self.path).run("p")["status"], "uncertain")

    def test_accepted_checkpoint_lost_ledger_evidence(self):
        self.assertEqual(self.pm.run("p")["status"], "accepted")
        with closing(sqlite3.connect(self.pm.resources.path)) as db, db:
            db.execute("DELETE FROM attempts WHERE action='approve'")
        with patch.object(EmployeeExecutor, "execute", side_effect=AssertionError):
            self.assertEqual(MockPM(self.path).run("p")["status"], "uncertain")

    def test_qa_usage_only(self):
        execute = EmployeeExecutor.execute

        def forged(executor, request):
            result, meta = execute(executor, request)
            return result, replace(meta, usage={"input": True, "output": 1})

        with patch.object(EmployeeExecutor, "execute", forged):
            self.assertEqual(self.pm.run("p")["status"], "uncertain")

    def test_missing_terminal_report(self):
        self.pm.run("p")
        with closing(sqlite3.connect(self.pm.resources.path)) as db, db:
            db.execute("DELETE FROM events")
        self.assertEqual(self.pm.snapshot("p")["status"], "uncertain")

    def test_settlement_exception_restart(self):
        with patch.object(self.pm.resources, "settle", side_effect=sqlite3.OperationalError):
            with self.assertRaises(sqlite3.OperationalError):
                self.pm.run("p")
        with patch.object(EmployeeExecutor, "execute", side_effect=AssertionError):
            self.assertEqual(MockPM(self.path).run("p")["status"], "uncertain")

    def test_orphan_report_prevents_replay(self):
        with patch.object(MockPM, "_review", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.pm.step("p")
        with closing(sqlite3.connect(self.pm.resources.path)) as db, db:
            db.execute("DELETE FROM attempts WHERE action='approve'")
            db.execute("UPDATE attempts SET qa_hold=2 WHERE action='implement'")
        with patch.object(EmployeeExecutor, "execute", side_effect=AssertionError("replay")):
            self.assertEqual(MockPM(self.path).run("p")["status"], "uncertain")

    def test_checkpoint_review_contradiction(self):
        self.pm.run("p")
        with self.pm._edit("p") as state:
            state["tasks"]["a"]["review"]["approved"] = False
        self.assertEqual(MockPM(self.path).snapshot("p")["status"], "uncertain")

    def test_cached_resource_handle_swap(self):
        handle = self.pm.resources
        other = MockPM(self.root / "other")
        os.replace(other.resources.path, handle.path)
        before = handle.path.read_bytes()
        with self.assertRaises(ValueError):
            handle.budget("p", 500)
        self.assertEqual(before, handle.path.read_bytes())

    def test_failed_test_event_blocks_review_dispatch(self):
        with self.pm._edit("p") as state:
            next(e for e in state["events"] if e["event"] == "tested")["passed"] = False
        with patch.object(EmployeeExecutor, "execute", side_effect=AssertionError("dispatch")):
            self.assertEqual(self.pm.run("p")["status"], "uncertain")

    def test_changed_checkpoint_test_blocks_review_dispatch(self):
        with self.pm._edit("p") as state:
            state["tasks"]["a"]["test"]["passed"] = False
        with patch.object(EmployeeExecutor, "execute", side_effect=AssertionError("dispatch")):
            self.assertEqual(MockPM(self.path).run("p")["status"], "uncertain")

    def test_stale_review_event_after_acceptance(self):
        self.pm.run("p")
        with self.pm._edit("p") as state:
            next(e for e in state["events"] if e["event"] == "reviewed")["revision"] = "old"
        self.assertEqual(self.pm.run("p")["status"], "uncertain")

    def test_missing_test_after_acceptance(self):
        self.pm.run("p")
        with self.pm._edit("p") as state:
            del state["tasks"]["a"]["test"]
        self.assertEqual(MockPM(self.path).run("p")["status"], "uncertain")

    def test_pm_substitution_prevents_quota_change(self):
        handle = self.pm.resources
        other = MockPM(self.root / "other")
        os.replace(other.path, self.pm.path)
        before = handle.path.read_bytes()
        with self.assertRaises(ValueError):
            handle.observe("exhausted")
        self.assertEqual(before, handle.path.read_bytes())
