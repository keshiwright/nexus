import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

from nexus_lab.codex_adapter import CodexAdapter, discover_executable, parse_jsonl
from nexus_lab.models import Sandbox, TaskSpec, TaskStatus
from nexus_lab.workflow_models import ExecutionPolicy


STREAM = "\n".join([
    "not JSON",
    "null",
    '{"type":"thread.started","thread_id":"thread-1"}',
    '{"type":"turn.started"}',
    '{"type":"item.completed","item":{"type":"agent_message","text":"draft"}}',
    '{"type":"item.completed","item":{"type":"command_execution","text":"ignore me"}}',
    '{"type":"item.completed","item":null}',
    '{"type":"item.completed","item":{"type":"agent_message","text":"final sk-testval"}}',
    '{"type":"turn.completed","usage":{"input_tokens":12,"output_tokens":3,"bad":false}}',
])


class DiscoveryTests(unittest.TestCase):
    def test_explicit_path_overrides_path_search(self):
        with patch("shutil.which") as which:
            self.assertEqual(discover_executable(sys.executable), Path(sys.executable).resolve())
            which.assert_not_called()

    def test_path_fallback(self):
        with patch("shutil.which", side_effect=[None, sys.executable]) as which:
            self.assertEqual(discover_executable(), Path(sys.executable).resolve())
            self.assertEqual(which.call_args_list, [call("codex.exe"), call("codex")])

    def test_missing_binary_and_shell_shim_are_rejected(self):
        with patch("shutil.which", return_value=None):
            with self.assertRaises(FileNotFoundError):
                discover_executable()
        with self.assertRaises(ValueError):
            discover_executable("unsafe.cmd")


class AdapterTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.workspace = Path(folder).resolve()
        self.adapter = CodexAdapter(self.workspace, sys.executable)
        self.popen = self.enterContext(patch("nexus_lab.codex_adapter.subprocess.Popen"))
        self.process = self.popen.return_value.__enter__.return_value
        self.process.communicate.return_value = (STREAM, "")
        self.process.returncode = 0
        self.sleep = self.enterContext(patch("nexus_lab.codex_adapter.time.sleep"))

    def test_closed_stdin_shell_free_scoped_command(self):
        prompt = "--sandbox danger-full-access & echo text"
        self.adapter.run(TaskSpec(prompt, sandbox=Sandbox.WORKSPACE_WRITE, timeout_seconds=7))
        command = self.popen.call_args.args[0]
        kwargs = self.popen.call_args.kwargs
        self.assertEqual(command, [
            str(Path(sys.executable).resolve()), "exec", "--json", "--ephemeral",
            "--skip-git-repo-check", "--sandbox", "workspace-write",
            "--cd", str(self.workspace), "--", prompt,
        ])
        self.assertEqual(kwargs["cwd"], self.workspace)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertFalse(kwargs["shell"])
        self.process.communicate.assert_called_once_with(timeout=7)

    def test_policy_default_and_persistent_sessions(self):
        prompt = "--flag & echo text"
        for ephemeral in (True, False):
            with self.subTest(ephemeral=ephemeral):
                policy = ExecutionPolicy(ephemeral=ephemeral, timeout_seconds=8)
                result = self.adapter.run_policy(prompt, policy)
                self.assertEqual(self.popen.call_args.args[0], [
                    str(Path(sys.executable).resolve()), "exec", "--json",
                    *(["--ephemeral"] if ephemeral else []),
                    "--skip-git-repo-check", "--sandbox", "read-only",
                    "--cd", str(self.workspace), "--", prompt,
                ])
                self.assertEqual(self.popen.call_args.kwargs["cwd"], self.workspace)
                self.assertEqual(self.popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
                self.assertIs(self.popen.call_args.kwargs["shell"], False)
                self.process.communicate.assert_called_with(timeout=8)
                self.assertEqual(result.status, TaskStatus.SUCCEEDED)
                self.assertEqual(result.thread_id, "thread-1")
                self.assertEqual(result.message, "final [REDACTED]")
                self.assertEqual(result.usage["input_tokens"], 12)

    def test_policy_approval_replaces_sandbox(self):
        policy = ExecutionPolicy(sandbox=Sandbox.WORKSPACE_WRITE, approve_for_me=True)
        self.adapter.run_policy("edit", policy)
        self.assertEqual(self.popen.call_args.args[0][1:], [
            "exec", "--json", "--ephemeral", "--skip-git-repo-check",
            "--approve-for-me", "--cd", str(self.workspace), "--", "edit",
        ])

    def test_policy_resume_scopes_options_to_the_correct_subcommand(self):
        for sandbox, approve in [
            (Sandbox.READ_ONLY, False), (Sandbox.WORKSPACE_WRITE, False),
            (Sandbox.WORKSPACE_WRITE, True),
        ]:
            with self.subTest(sandbox=sandbox, approve=approve):
                policy = ExecutionPolicy(
                    sandbox=sandbox, approve_for_me=approve,
                    ephemeral=False, resume_thread_id="thread-1",
                )
                self.adapter.run_policy("--continue", policy)
                self.assertEqual(self.popen.call_args.args[0][1:], [
                    "exec", *(["--approve-for-me"] if approve else []),
                    "resume", "--json", "--skip-git-repo-check",
                    *([] if approve else ["-c", f'sandbox_mode="{sandbox.value}"']),
                    "thread-1", "--", "--continue",
                ])
                self.assertEqual(self.popen.call_args.kwargs["cwd"], self.workspace)
                self.assertEqual(self.popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
                self.assertIs(self.popen.call_args.kwargs["shell"], False)

    def test_policy_retries_sanitize_and_report_every_attempt(self):
        self.process.communicate.side_effect = [
            subprocess.TimeoutExpired("private", 2),
            ("", "HTTP 503 Bearer hidden"), (STREAM, ""),
        ]
        results = []
        policy = ExecutionPolicy(timeout_seconds=2, max_retries=2, backoff_seconds=0.5)
        with self.assertLogs("nexus_lab.codex_adapter", "INFO") as log:
            result = self.adapter.run_policy(
                "private", policy, task_id="review", on_result=results.append
            )
        self.process.kill.assert_called_once_with()
        self.process.wait.assert_called_once_with()
        self.assertEqual(self.sleep.call_args_list, [call(0.5), call(1)])
        self.assertEqual([r.attempts for r in results], [1, 2, 3])
        self.assertEqual(results[0].status, TaskStatus.TIMED_OUT)
        self.assertEqual(results[1].error, "HTTP 503 Bearer [REDACTED]")
        self.assertIs(result, results[-1])
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)
        self.assertIn("task=review", log.output[0])
        self.assertNotIn("hidden", str(log.output))
        self.assertNotIn("private", str(log.output))

    def test_policy_rejects_unsafe_inputs_before_launch(self):
        for prompt in (" ", "-", "bad\0input"):
            with self.subTest(prompt=prompt), self.assertRaises(ValueError):
                self.adapter.run_policy(prompt, ExecutionPolicy())
        with self.assertRaises(ValueError):
            self.adapter.run_policy("read", ExecutionPolicy(), task_id="bad\nid")
        for thread in ("--last", "bad\nid"):
            with self.subTest(thread=thread), self.assertRaises(ValueError):
                self.adapter.run_policy(
                    "read", ExecutionPolicy(ephemeral=False, resume_thread_id=thread)
                )
        self.popen.assert_not_called()

    def test_parse_jsonl_and_final_message(self):
        events = list(parse_jsonl(STREAM))
        self.assertEqual([e.type for e in events], [
            "thread.started", "turn.started", "item.completed", "item.completed", "turn.completed"
        ])
        result = self.adapter.run(TaskSpec("read"))
        self.assertIn("read-only", self.popen.call_args.args[0])
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)
        self.assertEqual(result.thread_id, "thread-1")
        self.assertEqual(result.message, "final [REDACTED]")
        self.assertEqual(result.usage, {"input_tokens": 12, "output_tokens": 3})
        self.assertEqual(result.exit_code, 0)

    def test_timeout_kills_and_reaps(self):
        self.process.communicate.side_effect = subprocess.TimeoutExpired("secret", 3)
        result = self.adapter.run(TaskSpec("read", timeout_seconds=3))
        self.process.kill.assert_called_once_with()
        self.process.wait.assert_called_once_with()
        self.assertEqual(result.status, TaskStatus.TIMED_OUT)
        self.assertIsNone(result.exit_code)
        self.assertNotIn("secret", result.error)

    def test_nonzero_exit_overrides_completed_turn(self):
        self.process.returncode = 17
        self.process.communicate.return_value = (STREAM, "unauthorized Bearer secret")
        result = self.adapter.run(TaskSpec("read", max_retries=3))
        self.assertEqual(result.status, TaskStatus.FAILED)
        self.assertEqual(result.exit_code, 17)
        self.assertEqual(result.error, "unauthorized Bearer [REDACTED]")
        self.sleep.assert_not_called()

    def test_incomplete_or_failed_turn_with_zero_exit(self):
        for output in ("noise", '{"type":"turn.failed","error":{"message":"bad input"}}'):
            with self.subTest(output=output):
                self.process.communicate.return_value = (output, "")
                result = self.adapter.run(TaskSpec("read"))
                self.assertEqual(result.status, TaskStatus.FAILED)
                self.assertTrue(result.error)

    def test_retry_then_recover(self):
        failure = json.dumps({"type": "turn.failed", "error": {"message": "HTTP 503"}})
        self.process.communicate.side_effect = [
            (failure, ""), (failure, ""), (STREAM, "")
        ]
        results = []
        result = self.adapter.run(
            TaskSpec("read", max_retries=4, backoff_seconds=0.5), on_result=results.append
        )
        self.assertEqual(self.sleep.call_args_list, [call(0.5), call(1)])
        self.assertEqual([r.attempts for r in results], [1, 2, 3])
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)

    def test_exhaustion_and_backoff_cap(self):
        self.process.returncode = 1
        self.process.communicate.return_value = ("", "connection reset")
        result = self.adapter.run(TaskSpec("read", max_retries=3, backoff_seconds=20))
        self.assertEqual(result.status, TaskStatus.FAILED)
        self.assertEqual(self.popen.call_count, 4)
        self.assertEqual(self.sleep.call_args_list, [call(20), call(40), call(60)])

    def test_timeout_can_retry(self):
        self.process.communicate.side_effect = [subprocess.TimeoutExpired("x", 1), (STREAM, "")]
        result = self.adapter.run(TaskSpec("read", max_retries=1))
        self.assertEqual(result.attempts, 2)
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)
        self.sleep.assert_called_once_with(1.0)

    def test_launch_error_is_sanitized(self):
        self.popen.side_effect = OSError("failed gho_sensitive")
        with self.assertLogs("nexus_lab.codex_adapter", "INFO") as log:
            result = self.adapter.run(TaskSpec("private prompt"))
        self.assertEqual(result.status, TaskStatus.FAILED)
        self.assertNotIn("sensitive", repr(result) + str(log.output))
        self.assertNotIn("private prompt", str(log.output))

    def test_reject_invalid_controls_before_launch(self):
        for options in [
            {"sandbox": "danger-full-access"}, {"timeout_seconds": 0},
            {"timeout_seconds": float("nan")}, {"max_retries": -1},
            {"max_retries": 6}, {"backoff_seconds": float("inf")},
        ]:
            with self.subTest(options=options), self.assertRaises(ValueError):
                TaskSpec("read", **options)
        self.popen.assert_not_called()
