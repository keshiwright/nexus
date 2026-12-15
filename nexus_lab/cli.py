"""Local JSON command line interface."""

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from .git_isolation import GitIsolationError, validate_branch_name
from .models import Sandbox, TaskSpec, TaskStatus
from .orchestrator import Orchestrator
from .pipeline import PipelineEngine
from .queue_store import QueueStore
from .sanitizer import sanitize, sanitize_data
from .state_store import StateStore
from .workflow_models import (
    AcceptanceCriterion, ExecutionPolicy, ProductRequirement, ReviewFinding, Severity,
    WorkflowRecord, WorkflowStage,
)
from .workspace_lock import WorkspaceLockedError


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        super().error(sanitize(message))


def _attempt_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("--timeout", type=float, default=300, help="Seconds per attempt")
    command.add_argument("--retries", type=int, default=0, help="Transient retries, 0 to 5")
    command.add_argument("--backoff", type=float, default=1, help="Initial delay in seconds")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="nexus-lab", description="Use the current directory as the workspace.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Run one Codex task synchronously")
    run.add_argument("prompt")
    run.add_argument("--task-id", help="Unique local ID (default is a generated UUID)")
    run.add_argument("--codex", type=Path, help="Path to a trusted Codex executable")
    run.add_argument("--sandbox", choices=list(Sandbox), default=Sandbox.READ_ONLY)
    _attempt_options(run)
    status = commands.add_parser("status", help="Read one task record")
    status.add_argument("task_id")
    commands.add_parser("list", help="List local task summaries")

    submit = commands.add_parser("submit", help="Queue a new workflow")
    submit.add_argument("title")
    submit.add_argument("description")
    submit.add_argument("--task-id", help="Unique workflow ID (default is a generated UUID)")
    submit.add_argument("--criterion", action="append", default=[], help="Repeat for each criterion")
    submit.add_argument("--max-iterations", type=int, default=2, help="Corrections allowed (0 to 2)")
    submit.add_argument("--branch", help="Create a new Git branch on first resume")
    submit.add_argument("--worktree", action="store_true", help="Use a linked worktree with --branch")
    commands.add_parser("queue", help="List workflows in submission order")
    inspect = commands.add_parser("inspect", help="Read one workflow record")
    inspect.add_argument("task_id")

    resume = commands.add_parser("resume", help="Run a workflow until review or termination")
    resume.add_argument("task_id")
    resume.add_argument("--codex", type=Path, help="Path to a trusted Codex executable")
    _attempt_options(resume)
    resume.add_argument("--auto-approve", action="store_true",
                         help="Skip manual review and complete if QA passes")

    cancel = commands.add_parser("cancel", help="Cancel a nonterminal workflow")
    cancel.add_argument("task_id")
    cancel.add_argument("--reason", default="Cancelled by user")
    review = commands.add_parser("review", help="Submit a workflow review")
    review.add_argument("task_id")
    decision = review.add_mutually_exclusive_group(required=True)
    decision.add_argument("--approve", action="store_true")
    decision.add_argument("--reject", action="store_true")
    review.add_argument("--finding", action="append", default=[], metavar="SEVERITY:MESSAGE",
                        help="Repeat with critical, high, medium, low or info severity")
    return parser


def _finding(value: str) -> ReviewFinding:
    severity, _, message = value.partition(":")
    try:
        return ReviewFinding(Severity(severity.strip().lower()), message.strip())
    except ValueError:
        raise ValueError("Expected --finding SEVERITY:MESSAGE with a nonempty message") from None


def _workflow(args: argparse.Namespace, workspace: Path) -> WorkflowRecord:
    if args.command == "submit":
        if args.worktree and args.branch is None:
            raise ValueError("--worktree requires --branch")
        if args.branch is not None:
            validate_branch_name(args.branch)
        requirement = ProductRequirement(
            task_id=args.task_id if args.task_id is not None else uuid4().hex,
            title=args.title, description=args.description,
            acceptance_criteria=[AcceptanceCriterion(item) for item in args.criterion],
            max_corrective_iterations=args.max_iterations,
            branch_name=args.branch, use_worktree=args.worktree,
        )
        return PipelineEngine(workspace).submit(requirement)
    if args.command == "inspect":
        return QueueStore(workspace).load_workflow(args.task_id)
    if args.command == "resume":
        planning = ExecutionPolicy(
            sandbox=Sandbox.READ_ONLY, ephemeral=False, timeout_seconds=args.timeout,
            max_retries=args.retries, backoff_seconds=args.backoff,
        )
        implementation = replace(planning, sandbox=Sandbox.WORKSPACE_WRITE, approve_for_me=True)
        return PipelineEngine(workspace, args.codex).run_task(
            args.task_id, planning_policy=planning, impl_policy=implementation,
            auto_approve=args.auto_approve,
        )
    if args.command == "cancel":
        return PipelineEngine(workspace).cancel(args.task_id, args.reason)
    if args.command == "review":
        findings = [_finding(value) for value in args.finding]
        return PipelineEngine(workspace).submit_review(args.task_id, findings, approved=args.approve)
    raise ValueError("Unknown workflow command")


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    workspace = Path.cwd()
    try:
        if args.command == "run":
            spec = TaskSpec(
                prompt=args.prompt, sandbox=Sandbox(args.sandbox),
                timeout_seconds=args.timeout, max_retries=args.retries,
                backoff_seconds=args.backoff,
                **({"task_id": args.task_id} if args.task_id is not None else {}),
            )
            record = Orchestrator(workspace, args.codex).run(spec)
            print(json.dumps(sanitize_data(record.to_dict())))
            return 0 if record.status == TaskStatus.SUCCEEDED else 1
        exit_code = 0
        if args.command == "status":
            data = StateStore(workspace).load(args.task_id).to_dict()
        elif args.command == "list":
            data = [
                {"task_id": t.task_id, "status": t.status, "attempts": t.attempts,
                 "updated_at": t.updated_at}
                for t in StateStore(workspace).list_tasks()
            ]
        elif args.command == "queue":
            store = QueueStore(workspace)
            workflows = (store.load_workflow(task_id) for task_id in store.list_queue())
            data = [
                {"task_id": w.task_id, "stage": w.stage, "status": w.status,
                 "corrective_iterations": w.corrective_iterations, "updated_at": w.updated_at}
                for w in workflows
            ]
        else:
            workflow = _workflow(args, workspace)
            data = workflow.to_dict()
            if args.command == "resume" and workflow.stage == WorkflowStage.FAILURE:
                exit_code = 1
        print(json.dumps(sanitize_data(data)))
        return exit_code
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
    except (OSError, ValueError, WorkspaceLockedError, GitIsolationError) as exc:
        print(sanitize(str(exc)), file=sys.stderr)
        return 2
