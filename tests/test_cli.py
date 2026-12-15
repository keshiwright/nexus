import io
import json
import subprocess
import sys
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from nexus_lab.cli import main
from nexus_lab.models import TaskStatus
from nexus_lab.state_store import StateStore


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
