"""Local JSON command line interface."""

import argparse
import json
import sys
from pathlib import Path

from .models import Sandbox, TaskSpec, TaskStatus
from .orchestrator import Orchestrator
from .sanitizer import sanitize, sanitize_data
from .state_store import StateStore


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        super().error(sanitize(message))


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="nexus-lab", description="Use the current directory as the workspace.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Run one Codex task synchronously")
    run.add_argument("prompt")
    run.add_argument("--task-id", help="Unique local ID (default is a generated UUID)")
    run.add_argument("--codex", type=Path, help="Path to a trusted Codex executable")
    run.add_argument("--sandbox", choices=list(Sandbox), default=Sandbox.READ_ONLY)
    run.add_argument("--timeout", type=float, default=300, help="Seconds per attempt")
    run.add_argument("--retries", type=int, default=0, help="Transient retries, 0 to 5")
    run.add_argument("--backoff", type=float, default=1, help="Initial delay in seconds")
    status = commands.add_parser("status", help="Read one task record")
    status.add_argument("task_id")
    commands.add_parser("list", help="List local task summaries")
    return parser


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
        store = StateStore(workspace)
        if args.command == "status":
            data = store.load(args.task_id).to_dict()
        else:
            data = [
                {"task_id": t.task_id, "status": t.status, "attempts": t.attempts,
                 "updated_at": t.updated_at}
                for t in store.list_tasks()
            ]
        print(json.dumps(sanitize_data(data)))
        return 0
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
    except (OSError, ValueError) as exc:
        print(sanitize(str(exc)), file=sys.stderr)
        return 2
