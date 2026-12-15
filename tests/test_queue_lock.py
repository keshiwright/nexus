import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from nexus_lab.models import TaskStatus, timestamp
from nexus_lab.queue_store import QueueStore
from nexus_lab.workflow_models import (
    HandoffArtifact, ProductRequirement, ReviewFinding, Severity, WorkflowRecord, WorkflowStage,
)
from nexus_lab.workspace_lock import WorkspaceLock, WorkspaceLockedError


def workflow(task_id):
    return WorkflowRecord(ProductRequirement(task_id, "Queue task", "Check queue order"))


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir="."))).resolve()
        self.state = self.root / ".nexus_state"


class QueueTests(WorkspaceTests):
    def setUp(self):
        super().setUp()
        self.store = QueueStore(self.root)
        self.queue = self.state / "queue.json"

    def test_fifo_across_instances_skips_running_and_terminal(self):
        self.assertEqual(self.store.list_workflows(), [])
        self.assertEqual(self.store.list_queue(), [])
        self.assertIsNone(self.store.next_pending())
        self.assertFalse(self.state.exists())
        first, second, third = map(workflow, ("z", "a", "b"))
        for record in (first, second, third):
            self.store.enqueue(record)
        reopened = QueueStore(self.root)
        self.assertEqual(reopened.list_queue(), ["z", "a", "b"])
        self.assertEqual(reopened.list_workflows(), [second, third, first])
        self.assertEqual(reopened.next_pending(), first)
        self.assertEqual(reopened.next_pending(), first)
        first.status = TaskStatus.RUNNING
        reopened.save_workflow(first)
        second.stage = WorkflowStage.FAILURE
        reopened.save_workflow(second)
        self.assertEqual(self.store.next_pending(), third)
        third.stage = WorkflowStage.COMPLETION
        reopened.save_workflow(third)
        self.assertIsNone(self.store.next_pending())
        self.assertEqual(self.store.list_queue(), ["z", "a", "b"])

    def test_duplicate_and_failed_publications_leave_state_intact(self):
        record = workflow("first")
        self.store.enqueue(record)
        with self.assertRaises(FileExistsError):
            self.store.enqueue(workflow("first"))
        record.stage = WorkflowStage.TESTING
        with patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.store.save_workflow(record)
            with self.assertRaises(OSError):
                self.store.enqueue(workflow("next"))
        self.assertEqual(self.store.list_queue(), ["first"])
        self.assertIs(self.store.load_workflow("first").stage, WorkflowStage.PLANNING)
        self.assertEqual([p.name for p in (self.state / "workflows").iterdir()], ["first.json"])
        self.assertEqual(list(self.state.glob("tmp*")), [])

    def test_standalone_snapshot_does_not_change_queue(self):
        record = workflow("one")
        self.store.save_workflow(record)
        self.assertEqual(self.store.load_workflow("one"), record)
        self.assertEqual(self.store.list_queue(), [])
        with self.assertRaises(FileExistsError):
            self.store.enqueue(workflow("one"))
        record.corrective_iterations = 3
        with self.assertRaises(ValueError):
            self.store.save_workflow(record)
        self.assertEqual(self.store.load_workflow("one").corrective_iterations, 0)

    def test_workflow_and_artifact_redaction(self):
        record = workflow("one")
        record.findings.append(ReviewFinding(Severity.HIGH, "password=hidden"))
        self.store.enqueue(record)
        path = self.state / "workflows" / "one.json"
        self.assertNotIn("hidden", path.read_text(encoding="utf-8"))
        self.assertIn("[REDACTED]", self.store.load_workflow("one").findings[0].message)
        artifact = HandoffArtifact(
            "one", "report", WorkflowStage.REVIEW, "Bearer hidden",
            {"nested": [{"password": "hidden"}]},
        )
        report = self.store.save_artifact(artifact)
        self.assertEqual(report, self.state / "artifacts" / "one" / "report.json")
        contents = report.read_text(encoding="utf-8")
        self.assertNotIn("hidden", contents)
        data = json.loads(contents)
        self.assertEqual(data["payload"]["nested"][0]["password"], "[REDACTED]")
        self.assertEqual(data["stage"], "review")
        with self.assertRaises(FileExistsError):
            self.store.save_artifact(HandoffArtifact("one", "report"))
        self.assertEqual(report.read_text(encoding="utf-8"), contents)

    def test_reject_unsafe_ids_and_redirected_paths(self):
        for value in ("../outside", r"..\outside", "nul", "a:b", "a/b"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store.load_workflow(value)
            with self.assertRaises(ValueError):
                HandoffArtifact("id", value)
        self.assertFalse(self.state.exists())
        for name in (".nexus_state", "artifacts", "one", "report.json"):
            with self.subTest(name=name), patch.object(
                Path, "is_junction", lambda path: path.name == name
            ), self.assertRaises(ValueError):
                self.store.save_artifact(HandoffArtifact("one", "report"))
        with patch.object(Path, "is_symlink", return_value=True), self.assertRaises(ValueError):
            self.store.enqueue(workflow("one"))

    def test_invalid_queue_and_mismatched_or_corrupt_records(self):
        self.store.enqueue(workflow("one"))
        for data in (["../outside"], ["one", "one"], {}, [None]):
            self.queue.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "^Invalid workflow queue$"):
                self.store.next_pending()
        path = self.state / "workflows" / "one.json"
        for contents in ("{", "null", json.dumps(workflow("two").to_dict())):
            path.write_text(contents, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "^Invalid workflow for task one$"):
                self.store.load_workflow("one")


class LockTests(WorkspaceTests):
    def setUp(self):
        super().setUp()
        self.path = self.state / "workspace.lock"

    def write_lock(self, acquired_at, pid=123):
        self.state.mkdir(exist_ok=True)
        data = {"owner_id": "previous", "pid": pid, "acquired_at": acquired_at}
        self.path.write_text(json.dumps(data), encoding="utf-8")

    def test_contention_metadata_and_release(self):
        contender = WorkspaceLock(self.root, "second", stale_seconds=0)
        with WorkspaceLock(self.root, "first") as lock:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.assertEqual(data["owner_id"], "first")
            self.assertEqual(data["pid"], os.getpid())
            self.assertTrue(data["acquired_at"])
            with self.assertRaises(WorkspaceLockedError):
                contender.acquire()
            contender.release()
            self.assertTrue(self.path.exists())
            with self.assertRaises(WorkspaceLockedError):
                lock.acquire()
        self.assertFalse(self.path.exists())
        with contender:
            lock.release()
            self.assertTrue(self.path.exists())
        self.assertFalse(self.path.exists())

    def test_exception_and_write_failure_cleanup(self):
        lock = WorkspaceLock(self.root, "one")
        with self.assertRaisesRegex(RuntimeError, "aborted"):
            with lock:
                raise RuntimeError("aborted")
        self.assertFalse(self.path.exists())
        with patch("json.dump", side_effect=OSError("disk full")), self.assertRaises(OSError):
            lock.acquire()
        self.assertFalse(self.path.exists())

    def test_stale_dead_owner_recovered_but_fresh_or_live_owner_preserved(self):
        self.write_lock(timestamp())
        lock = WorkspaceLock(self.root, "next")
        with patch("nexus_lab.workspace_lock._process_gone", return_value=True):
            with self.assertRaises(WorkspaceLockedError):
                lock.acquire()
        self.write_lock(0, pid=os.getpid())
        with self.assertRaises(WorkspaceLockedError):
            lock.acquire()
        self.write_lock("2000-01-01T00:00:00+00:00")
        with patch("nexus_lab.workspace_lock._process_gone", return_value=True), lock:
            self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["owner_id"], "next")
        self.assertFalse(self.path.exists())

    def test_release_does_not_remove_replacement(self):
        lock = WorkspaceLock(self.root, "previous")
        lock.acquire()
        self.path.unlink()
        self.write_lock(0, pid=os.getpid())
        lock.release()
        self.assertTrue(self.path.exists())

    def test_invalid_lock_and_paths_fail_closed(self):
        for interval in (-1, float("nan"), float("inf"), True):
            with self.assertRaises(ValueError):
                WorkspaceLock(self.root, "one", interval)
        lock = WorkspaceLock(self.root, "one")
        with patch.object(Path, "is_junction", return_value=True), self.assertRaises(ValueError):
            lock.acquire()
        self.state.mkdir()
        self.path.write_text("invalid", encoding="utf-8")
        with self.assertRaises(WorkspaceLockedError):
            lock.acquire()
        self.assertEqual(self.path.read_text(encoding="utf-8"), "invalid")
