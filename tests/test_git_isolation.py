import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from nexus_lab.git_isolation import (
    GitIsolationError, IsolatedWorkspace, cleanup_isolated_workspace,
    create_isolated_workspace, validate_branch_name,
)


class GitIsolationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir="."))).resolve()
        self.run = self.enterContext(patch("nexus_lab.git_isolation.subprocess.run"))
        self.run.return_value.stdout = ""

    def test_valid_branch_names(self):
        for name in ("topic", "feature/task-2", "fix/a.b_3", "release/v1.0"):
            with self.subTest(name=name):
                self.assertEqual(validate_branch_name(name), name)

    def test_unsafe_branch_and_base_rejected_before_git(self):
        for name in (
            None, "", "-force", "a..b", "a b", "a\tb", "a\nb", "a\x00b", "a\x7fb",
            "a\u0085b", "a@{b", "a//b", "a.lock", "a.lock/b", "a/", "/a", ".a",
            "a/.b", "a.", "HEAD", "@", "a:b", "a?", "a*", "a[", "a\\b", "a~", "a^",
        ):
            with self.subTest(branch=name), self.assertRaises(ValueError):
                create_isolated_workspace(self.root, name)
        for base in ("", "--orphan", "a\0b", "bad\nref"):
            with self.subTest(base=base), self.assertRaises(ValueError):
                create_isolated_workspace(self.root, "task", base_ref=base)
        self.run.assert_not_called()

    def test_switch_and_cleanup_commands(self):
        isolated = create_isolated_workspace(self.root, "task", base_ref="HEAD~1")
        self.assertEqual(isolated, IsolatedWorkspace(self.root, self.root, "task", False))
        self.run.return_value.stdout = "task\n"
        cleanup_isolated_workspace(isolated, delete_branch=True)
        self.assertEqual([c.args[0] for c in self.run.call_args_list], [
            ["git", "rev-parse", "--show-prefix"],
            ["git", "switch", "--no-overwrite-ignore", "-c", "task", "HEAD~1"],
            ["git", "branch", "--show-current"],
            ["git", "checkout", "--no-overwrite-ignore", "-", "--"],
            ["git", "branch", "-d", "--", "task"],
        ])
        for call in self.run.call_args_list:
            self.assertEqual(call.kwargs["cwd"], self.root)
            self.assertIs(call.kwargs["shell"], False)
            self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
            for option in ("check", "capture_output", "text"):
                self.assertIs(call.kwargs[option], True)

    def test_linked_worktree_commands(self):
        path = self.root / "task dir"
        isolated = create_isolated_workspace(
            self.root, "feature/a", use_worktree=True, worktree_dir=path
        )
        self.assertEqual(isolated, IsolatedWorkspace(self.root, path, "feature/a", True))
        self.assertEqual(self.run.call_args.args[0], [
            "git", "worktree", "add", "-b", "feature/a", str(path), "HEAD",
        ])
        self.run.side_effect = [
            subprocess.CompletedProcess([], 0, stdout=value) for value in ("feature/a", "", "")
        ]
        cleanup_isolated_workspace(isolated)
        self.assertEqual(self.run.call_args.args[0], ["git", "worktree", "remove", str(path)])
        self.assertEqual(self.run.call_args.kwargs["cwd"], self.root)

    def test_git_errors_are_wrapped_and_redacted(self):
        for failure in (
            FileNotFoundError("git unavailable"),
            subprocess.CalledProcessError(1, ["git"], stderr="error Bearer hidden"),
        ):
            self.run.side_effect = failure
            with self.subTest(error=type(failure)), self.assertRaises(GitIsolationError) as ctx:
                create_isolated_workspace(self.root, "task")
            self.assertNotIn("hidden", str(ctx.exception))


@unittest.skipUnless(shutil.which("git"), "Git is required for integration tests")
class GitIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory(dir="."))).resolve()
        self.root = self.folder / "repo"
        self.root.mkdir()
        self.git("init", "-b", "main")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "--no-gpg-sign", "--allow-empty", "-m", "fixture")

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args], cwd=cwd or self.root, check=True, shell=False,
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
        ).stdout.strip()

    def test_in_place_branch_restores_checkout_and_retains_branch(self):
        isolated = create_isolated_workspace(self.root, "feature/task")
        self.assertEqual(self.git("branch", "--show-current"), "feature/task")
        cleanup_isolated_workspace(isolated)
        self.assertEqual(self.git("branch", "--show-current"), "main")
        self.assertEqual(self.git("rev-parse", "feature/task"), self.git("rev-parse", "HEAD"))
        with self.assertRaises(GitIsolationError):
            create_isolated_workspace(self.root, "feature/task")
        self.assertEqual(self.git("branch", "--show-current"), "main")

    def test_branch_deletion_and_changed_checkout(self):
        isolated = create_isolated_workspace(self.root, "task")
        self.git("switch", "main")
        with self.assertRaises(GitIsolationError):
            cleanup_isolated_workspace(isolated, delete_branch=True)
        self.assertEqual(self.git("branch", "--list", "task"), "task")
        self.git("switch", "task")
        cleanup_isolated_workspace(isolated, delete_branch=True)
        self.assertEqual(self.git("branch", "--list", "task"), "")

    def test_detached_head_restored_after_branch_cleanup(self):
        self.git("switch", "--detach", "HEAD")
        isolated = create_isolated_workspace(self.root, "task")
        cleanup_isolated_workspace(isolated, delete_branch=True)
        self.assertEqual(self.git("branch", "--show-current"), "")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "main"))

    def test_occupied_destination_and_nested_root_leave_no_branch(self):
        target = self.root / "occupied"
        target.mkdir()
        local = target / "local.txt"
        local.write_text("preserve", encoding="utf-8")
        with self.assertRaises(GitIsolationError):
            create_isolated_workspace(self.root, "task", use_worktree=True, worktree_dir=target)
        with self.assertRaises(GitIsolationError):
            create_isolated_workspace(target, "task")
        self.assertEqual(self.git("branch", "--list", "task"), "")
        self.assertEqual(local.read_text(encoding="utf-8"), "preserve")

    def test_linked_worktree_preserves_primary_checkout(self):
        target = self.folder / "linked checkout"
        isolated = create_isolated_workspace(
            self.root, "task", use_worktree=True, worktree_dir=target
        )
        self.assertEqual(self.git("branch", "--show-current", cwd=target), "task")
        self.assertEqual(self.git("branch", "--show-current"), "main")
        cleanup_isolated_workspace(isolated, delete_branch=True)
        self.assertFalse(target.exists())
        self.assertEqual(self.git("branch", "--list", "task"), "")
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)

    def test_default_worktree_refuses_dirty_cleanup(self):
        isolated = create_isolated_workspace(self.root, "feature/a", use_worktree=True)
        target = isolated.workspace_path
        self.assertTrue(target.is_relative_to(self.root / ".nexus_state"))
        (self.root / ".git/info/exclude").write_text("ignored.txt\n", encoding="utf-8")
        for name in ("local.txt", "ignored.txt"):
            local = target / name
            local.write_text("preserve", encoding="utf-8")
            with self.subTest(name=name), self.assertRaises(GitIsolationError):
                cleanup_isolated_workspace(isolated, delete_branch=True)
            self.assertEqual(local.read_text(encoding="utf-8"), "preserve")
            local.unlink()
        cleanup_isolated_workspace(isolated)
        self.assertFalse(target.exists())
        self.assertEqual(self.git("branch", "--list", "feature/a"), "feature/a")
