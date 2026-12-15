import io
import json
import subprocess
import sys
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID

from nexus_lab.cli import main
from nexus_lab.git_isolation import GitIsolationError
from nexus_lab.models import ExecutionResult, Sandbox, TaskStatus
from nexus_lab.queue_store import QueueStore
from nexus_lab.state_store import StateStore
from nexus_lab.workflow_models import ExecutionPolicy
from nexus_lab.workspace_lock import WorkspaceLock


class CliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.popen = self.enterContext(patch("nexus_lab.codex_adapter.subprocess.Popen"))
        self.process = self.popen.return_value.__enter__.return_value
        self.process.returncode = 0
        self.process.communicate.return_value = (
            '{"type":"item.completed","item":{"type":"agent_message","text":"Bearer hidden"}}\n'
            '{"type":"turn.completed"}', ""
        )
        self.run_args = [
            "run", "--task-id", "task-1", "--codex", sys.executable, "private prompt"
        ]

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_run_status_list(self):
        self.assertEqual(self.invoke("list"), (0, "[]\n", ""))
        code, output, err = self.invoke(*self.run_args)
        self.assertEqual((code, err), (0, ""))
        record = json.loads(output)
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(record["result"]["message"], "Bearer [REDACTED]")
        self.assertEqual(self.invoke("status", "task-1"), (0, output, ""))
        summary = json.loads(self.invoke("list")[1])
        self.assertEqual([t["task_id"] for t in summary], ["task-1"])
        self.assertNotIn("result", summary[0])
        self.popen.assert_called_once()
        for path in self.root.glob("*/*"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("private prompt", text)
            self.assertNotIn("hidden", text)

    def test_retry_records_progress_and_sanitized_attempts(self):
        good_output = self.process.communicate.return_value
        store = StateStore(self.root)

        def respond(**kwargs):
            current = store.load("task-1")
            self.assertEqual(current.status, TaskStatus.RUNNING)
            if current.attempts == 0:
                return "", "HTTP 429 x-antigravity-csrf-token: private_value"
            return good_output

        self.process.communicate.side_effect = respond
        with patch("time.sleep") as sleep:
            code, output, _ = self.invoke(*self.run_args, "--retries", "1", "--backoff", "2")
            sleep.assert_called_once_with(2)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["attempts"], 2)
        logs = (self.root / "logs/task-1.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("private_value", logs)
        self.assertEqual([json.loads(line)["status"] for line in logs.splitlines()],
                         ["failed", "succeeded"])

    def test_duplicate_or_invalid_task_does_not_launch(self):
        self.assertEqual(self.invoke(*self.run_args)[0], 0)
        self.assertEqual(self.invoke(*self.run_args)[0], 2)
        self.assertEqual(self.invoke("run", "test", "--task-id", "../unsafe")[0], 2)
        self.assertEqual(self.invoke("status", "missing")[0], 2)
        self.popen.assert_called_once()

    def test_timeout_is_persisted(self):
        self.process.communicate.side_effect = subprocess.TimeoutExpired("private prompt", 2)
        code, output, _ = self.invoke(*self.run_args, "--timeout", "2")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output)["status"], "timed_out")
        self.assertEqual(self.invoke("status", "task-1")[1], output)

    def test_nonzero_exit_and_generated_id(self):
        self.process.returncode = 2
        self.process.communicate.return_value = ("", "invalid github_pat_hidden")
        code, output, _ = self.invoke("run", "read", "--codex", sys.executable)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output)["status"], "failed")
        self.assertEqual(len(json.loads(output)["task_id"]), 32)
        self.assertNotIn("hidden", output)

    def test_interrupt_stops_process_and_updates_state(self):
        self.process.communicate.side_effect = KeyboardInterrupt
        self.assertEqual(self.invoke(*self.run_args)[0], 130)
        self.process.kill.assert_called_once()
        self.assertEqual(StateStore(self.root).load("task-1").status, TaskStatus.FAILED)

    def test_argument_error_sanitized(self):
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            main(["run", "test", "--sandbox", "sk-hidden"])
        self.assertEqual(caught.exception.code, 2)
        self.assertNotIn("hidden", err.getvalue())
        self.popen.assert_not_called()

    def invoke_json(self, *args):
        code, output, err = self.invoke(*args)
        self.assertEqual((code, err), (0, ""))
        return json.loads(output)

    def test_submit_defaults_and_inspect_full_record(self):
        record = self.invoke_json("submit", "Title", "Description")
        requirement = record["requirement"]
        task_id = requirement["task_id"]
        self.assertEqual(UUID(task_id).version, 4)
        self.assertEqual(UUID(task_id).hex, task_id)
        self.assertEqual(requirement, {
            "task_id": task_id, "title": "Title", "description": "Description",
            "acceptance_criteria": [], "max_corrective_iterations": 2,
            "branch_name": None, "use_worktree": False,
        })
        self.assertEqual((record["stage"], record["status"]), ("planning", "pending"))
        self.assertEqual(record, QueueStore(self.root).load_workflow(task_id).to_dict())
        self.assertEqual(self.invoke_json("inspect", task_id), record)
        self.popen.assert_not_called()

    def test_submit_options_and_fifo_queue_including_cancelled(self):
        self.assertEqual(self.invoke_json("queue"), [])
        first = self.invoke_json(
            "submit", "Title", "Bearer hidden", "--task-id", "z",
            "--criterion", "First", "--criterion", "Second", "--max-iterations", "1",
            "--branch", "feature/test", "--worktree",
        )
        req = first["requirement"]
        self.assertEqual(req["description"], "Bearer [REDACTED]")
        self.assertEqual([c["description"] for c in req["acceptance_criteria"]], ["First", "Second"])
        self.assertEqual(req["max_corrective_iterations"], 1)
        self.assertEqual(req["branch_name"], "feature/test")
        self.assertTrue(req["use_worktree"])
        second = self.invoke_json("submit", "Next", "Details", "--task-id", "a")
        cancelled = self.invoke_json("cancel", "z")
        self.assertIn("Cancelled by user", cancelled["checkpoints"][-1]["summary"])
        self.assertEqual(self.invoke_json("queue"), [
            {"task_id": "z", "stage": "failure", "status": "failed",
             "corrective_iterations": 0, "updated_at": cancelled["updated_at"]},
            {"task_id": "a", "stage": "planning", "status": "pending",
             "corrective_iterations": 0, "updated_at": second["updated_at"]},
        ])
        self.popen.assert_not_called()

    def test_phase_one_tasks_and_workflows_are_listed_separately(self):
        self.invoke_json("submit", "Title", "Description", "--task-id", "work")
        self.assertEqual(self.invoke_json("list"), [])
        task = self.invoke_json(*self.run_args)
        self.assertEqual(self.invoke_json("status", "task-1"), task)
        self.assertEqual([item["task_id"] for item in self.invoke_json("list")], ["task-1"])
        self.assertEqual([item["task_id"] for item in self.invoke_json("queue")], ["work"])

    def test_phase_one_task_named_queue_remains_readable(self):
        task = self.invoke_json("run", "Prompt", "--task-id", "queue", "--codex", sys.executable)
        self.assertEqual(self.invoke_json("list")[0]["task_id"], "queue")
        self.assertEqual(self.invoke_json("status", "queue"), task)

    def test_cancel_custom_reason_and_terminal_state(self):
        self.invoke_json("submit", "Title", "Description", "--task-id", "job")
        cancelled = self.invoke_json("cancel", "job", "--reason", "Skipped password=hidden")
        self.assertIn("Skipped password=[REDACTED]", cancelled["checkpoints"][-1]["summary"])
        for command in ("cancel", "resume"):
            self.assertEqual(self.invoke(command, "job")[0], 2)
        self.assertEqual(self.invoke_json("inspect", "job"), cancelled)
        self.popen.assert_not_called()

    @patch("nexus_lab.pipeline.subprocess.run")
    @patch("nexus_lab.pipeline.CodexAdapter")
    def test_resume_custom_policies_and_auto_approval(self, adapter, suite):
        adapter.return_value.run_policy.return_value = ExecutionResult(TaskStatus.SUCCEEDED)
        suite.return_value = subprocess.CompletedProcess([], 0, "passed", "")
        self.invoke_json("submit", "Title", "Description", "--task-id", "job")
        result = self.invoke_json(
            "resume", "job", "--codex", sys.executable, "--timeout", "12.5",
            "--retries", "3", "--backoff", "0.5", "--auto-approve",
        )
        adapter.assert_called_with(self.root, Path(sys.executable))
        plan, implement = adapter.return_value.run_policy.call_args_list
        self.assertEqual(plan.args[1], ExecutionPolicy(
            Sandbox.READ_ONLY, ephemeral=False, timeout_seconds=12.5, max_retries=3,
            backoff_seconds=0.5,
        ))
        self.assertEqual(implement.args[1], ExecutionPolicy(
            Sandbox.WORKSPACE_WRITE, approve_for_me=True, ephemeral=False,
            timeout_seconds=12.5, max_retries=3, backoff_seconds=0.5,
        ))
        self.assertEqual(result["stage"], "completion")
        self.assertTrue(result["approved"])
        self.assertEqual(self.invoke_json("inspect", "job"), result)

    def test_resume_failure_returns_one_and_preserves_defaults(self):
        self.invoke_json("submit", "Title", "Description", "--task-id", "job")
        self.process.returncode = 1
        code, output, err = self.invoke("resume", "job", "--codex", sys.executable)
        self.assertEqual((code, err), (1, ""))
        record = json.loads(output)
        self.assertEqual(record["stage"], "failure")
        self.assertEqual(record["policy"], {
            "sandbox": "read-only", "approve_for_me": False, "ephemeral": False,
            "timeout_seconds": 300, "max_retries": 0, "backoff_seconds": 1,
            "resume_thread_id": None,
        })
        self.assertEqual(self.invoke_json("inspect", "job"), record)
        self.popen.assert_called_once()

    @patch("nexus_lab.pipeline.subprocess.run")
    def test_manual_review_reject_correct_and_approve(self, suite):
        suite.return_value = subprocess.CompletedProcess([], 0, "passed", "")
        self.invoke_json("submit", "Title", "Description", "--task-id", "job")
        resume = ("resume", "job", "--codex", sys.executable)
        pending = self.invoke_json(*resume)
        self.assertEqual(pending["stage"], "review")
        for finding in ("no-colon", "unknown:bad", "low:  ", ":missing"):
            with self.subTest(finding=finding):
                self.assertEqual(self.invoke("review", "job", "--approve", "--finding", finding)[0], 2)
        self.assertEqual(self.invoke_json("inspect", "job"), pending)
        rejected = self.invoke_json(
            "review", "job", "--reject", "--finding", "medium:Missing edge case: empty queue",
            "--finding", "info:Clarify help",
        )
        self.assertEqual((rejected["stage"], rejected["corrective_iterations"]), ("correction", 1))
        self.assertEqual([(f["severity"], f["message"]) for f in rejected["findings"]], [
            ("medium", "Missing edge case: empty queue"), ("info", "Clarify help"),
        ])
        self.assertEqual(self.invoke_json(*resume)["stage"], "review")
        approved = self.invoke_json("review", "job", "--approve")
        self.assertEqual(approved["stage"], "completion")
        self.assertTrue(approved["approved"])
        self.assertEqual(suite.call_count, 2)

    @patch("nexus_lab.pipeline.subprocess.run")
    def test_high_finding_blocks_approval_at_iteration_limit(self, suite):
        suite.return_value = subprocess.CompletedProcess([], 0, "passed", "")
        self.invoke_json("submit", "Title", "Details", "--task-id", "job", "--max-iterations", "0")
        self.invoke_json("resume", "job", "--codex", sys.executable)
        blocked = self.invoke_json("review", "job", "--approve", "--finding", "high:Missing check")
        self.assertEqual(blocked["stage"], "failure")
        self.assertEqual(blocked["corrective_iterations"], 0)
        self.assertFalse(blocked["approved"])

    def test_workflow_validation_before_execution(self):
        submit = ("submit", "Title", "Description", "--task-id", "job")
        record = self.invoke_json(*submit)
        for args in (
            submit, ("submit", " ", "Description"), ("submit", "Title", "Desc", "--task-id", ""),
            ("submit", "Title", "Desc", "--criterion", " "),
            ("submit", "Title", "Desc", "--max-iterations", "3"),
            ("submit", "Title", "Desc", "--branch", "../unsafe"),
            ("submit", "Title", "Desc", "--worktree"),
            ("inspect", "../bad"), ("inspect", "missing"), ("review", "job", "--approve"),
            ("resume", "job", "--timeout", "nan"), ("resume", "job", "--retries", "6"),
            ("resume", "job", "--backoff", "0"),
        ):
            with self.subTest(args=args):
                code, output, err = self.invoke(*args)
                self.assertEqual((code, output), (2, ""))
                self.assertTrue(err)
        self.assertEqual(self.invoke_json("inspect", "job"), record)
        self.popen.assert_not_called()

    def test_review_requires_exactly_one_decision(self):
        for flags in ([], ["--approve", "--reject"]):
            with self.subTest(flags=flags), self.assertRaises(SystemExit) as caught:
                self.invoke("review", "job", *flags)
            self.assertEqual(caught.exception.code, 2)

    def test_resume_reports_lock_and_git_errors(self):
        self.invoke_json("submit", "Title", "Description", "--task-id", "job", "--branch", "test")
        with WorkspaceLock(self.root, "other"):
            self.assertEqual(self.invoke("resume", "job"), (2, "", "Workspace is locked\n"))
        with patch("nexus_lab.pipeline.create_isolated_workspace",
                   side_effect=GitIsolationError("Git error password=hidden")):
            self.assertEqual(self.invoke("resume", "job"), (2, "", "Git error password=[REDACTED]\n"))
        self.popen.assert_not_called()
