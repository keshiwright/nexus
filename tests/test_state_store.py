import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from nexus_lab.models import ExecutionResult, Sandbox, TaskStateRecord, TaskStatus
from nexus_lab.state_store import StateStore


class StateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = StateStore(self.root)
        self.record = TaskStateRecord("task-1", Sandbox.READ_ONLY)

    def test_round_trip_across_instances(self):
        self.assertEqual(self.store.list_tasks(), [])
        self.store.save(self.record, create=True)
        self.record.status = TaskStatus.SUCCEEDED
        self.record.attempts = 2
        self.record.result = ExecutionResult(
            TaskStatus.SUCCEEDED, 0, "done", "thread", {"input_tokens": 2}, attempts=2
        )
        self.store.save(self.record)
        reopened = StateStore(self.root)
        saved = reopened.load("task-1")
        self.assertEqual(saved, self.record)
        self.assertIs(saved.result.status, TaskStatus.SUCCEEDED)
        self.assertIs(saved.sandbox, Sandbox.READ_ONLY)
        self.assertEqual(reopened.list_tasks(), [saved])

    def test_no_overwrite_on_duplicate_and_failed_update(self):
        self.store.save(self.record, create=True)
        with self.assertRaises(FileExistsError):
            self.store.save(self.record, create=True)
        self.record.status = TaskStatus.RUNNING
        with patch("os.replace", side_effect=OSError("disk error")), self.assertRaises(OSError):
            self.store.save(self.record)
        self.assertEqual(self.store.load("task-1").status, TaskStatus.PENDING)
        self.assertEqual([p.name for p in (self.root / ".nexus_state").iterdir()], ["task-1.json"])

    def test_reject_unsafe_ids(self):
        for value in ["..", "../escape", r"..\outside", "C:bad", "NUL", "com1", "sk-secret"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store.load(value)
        self.assertFalse((self.root / ".nexus_state").exists())

    def test_refuse_redirected_runtime_directory(self):
        with patch.object(Path, "is_junction", return_value=True), self.assertRaises(ValueError):
            self.store.save(self.record)

    def test_reject_hard_linked_log(self):
        source = self.root / "untouched"
        source.write_text("unchanged", encoding="utf-8")
        (self.root / "logs").mkdir()
        os.link(source, self.root / "logs" / "task-1.jsonl")
        with self.assertRaises(ValueError):
            self.store.log_attempt("task-1", ExecutionResult(TaskStatus.FAILED))
        self.assertEqual(source.read_text(encoding="utf-8"), "unchanged")

    def test_corrupt_state_error_omits_contents(self):
        self.store.save(self.record)
        path = self.root / ".nexus_state" / "task-1.json"
        path.write_text('{"task_id":"task-1","status":"sensitive"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "^Invalid state for task task-1$"):
            self.store.load("task-1")

    def test_persistence_redacts_even_direct_writes(self):
        self.record.result = ExecutionResult(
            TaskStatus.FAILED, error="OPENAI_API_KEY=hidden", message="gho_hidden"
        )
        self.store.save(self.record)
        self.store.log_attempt("task-1", self.record.result)
        for path in self.root.glob("*/*"):
            contents = path.read_text(encoding="utf-8")
            self.assertNotIn("hidden", contents)
            self.assertIn("[REDACTED]", contents)
