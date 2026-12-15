# Hydrogen and Astra workflow

Hydrogen and Astra follow this process for individual tasks and queued workflows. Phase 1 uses `run`, `status`, and `list`. The [Phase 2 CLI](../README.md#phase-2-cli-for-workflows) records review decisions. The team assigns reviewers.

## 1. Define and delegate

Hydrogen specifies the expected behavior, acceptance checks, permitted files, and exclusions. Before delegation, confirm the workspace and choose the least permissive sandbox. Use `read-only` for inspection and `workspace-write` only for approved edits. Never request unrestricted access or include credentials or tokens in task material.

For Phase 2, use `submit` with one `--criterion` per check. Choose `--branch NAME --worktree` to isolate changes in a linked checkout, or `--branch NAME` to switch branches in place. Without a branch, edits go directly into the current workspace. Run `queue` from the original workspace to find the task ID.

## 2. Implement and verify

Astra checks the initial working tree, makes the scoped changes, and runs the relevant checks. In Phase 2, `resume TASK_ID` runs planning, implementation, and tests before pausing at review. Run these checks in the checkout where the changes were made.

```powershell
git status --short
git diff
git diff --cached
python -m unittest discover -s tests -v
```

Inspect new untracked files separately. For CLI changes, compare each affected command's `--help` with the README and check both phases in `tests/test_cli.py`. Astra reports the files changed, results for each criterion, and any skipped checks or risks.

## 3. Review independently

Hydrogen inspects the changes, repeats the relevant checks, and verifies each acceptance criterion. Check for unrelated edits, exposed secrets, unsafe sandbox settings, and accidental inclusion of `.nexus_state/` or `logs/`. Return specific findings with the expected and observed behavior.

From the original workspace, use `inspect TASK_ID` to read checkpoints and test results. Record sign-off with `review TASK_ID --approve` or request changes with `review TASK_ID --reject --finding "high:Missing edge case"`. Failed tests and critical or high findings block approval even with `--approve`.

## 4. Correct and re-review

Each corrective cycle consists of Astra fixing the findings and rerunning checks, followed by Hydrogen independently reviewing the revision. Allow at most **two cycles** after the initial review. If findings remain after the second cycle, stop before committing and report the unresolved issues to the user. Codex execution retries are separate from review cycles.

At `correction`, run `resume TASK_ID` again to apply the fix and repeat testing and review. To stop early, use `cancel TASK_ID` after the workspace lock is released. Cancellation cannot interrupt an active resume or undo edits.

## 5. Close the task

After Hydrogen signs off, commit only the approved files if the task permits it. Otherwise, leave the changes uncommitted. Check `git status --short` again and report the outcome. The pipeline leaves branches and worktrees in place for manual cleanup. A remote push or deployment requires explicit approval.
