# Hydrogen and Astra workflow

Hydrogen and Astra follow this review process for Phase 1 changes. The CLI runs individual tasks. It does not assign reviewers or enforce sign-off.

## 1. Define and delegate

Hydrogen specifies the expected behavior, acceptance checks, permitted files, and exclusions. Before delegation, confirm the workspace and choose the least permissive sandbox. Use `read-only` for inspection and `workspace-write` only for approved edits. Never request unrestricted access or include credentials or tokens in task material.

## 2. Implement and verify

Astra checks the initial working tree, makes the scoped changes, and runs the relevant checks. From the repository root, use the following commands for the standard review.

```powershell
git status --short
git diff
git diff --cached
python -m unittest discover -s tests -v
```

Inspect new untracked files separately. For CLI changes, compare `python -m nexus_lab run --help` with the README and check the mocked `run`, `status`, and `list` tests. Astra reports the files changed, results for each criterion, and any skipped checks or risks.

## 3. Review independently

Hydrogen inspects the changes, repeats the relevant checks, and verifies each acceptance criterion. Check for unrelated edits, exposed secrets, unsafe sandbox settings, and accidental inclusion of `.nexus_state/` or `logs/`. Return specific findings with the expected and observed behavior.

## 4. Correct and re-review

Each corrective cycle consists of Astra fixing the findings and rerunning checks, followed by Hydrogen independently reviewing the revision. Allow at most **two cycles** after the initial review. If findings remain after the second cycle, stop before committing and report the unresolved issues to the user. Codex execution retries are separate from review cycles.

## 5. Close the task

After Hydrogen signs off, commit only the approved files if the task permits it. Otherwise, leave the changes uncommitted. Check `git status --short` again and report the outcome. A remote push or deployment requires explicit approval.
