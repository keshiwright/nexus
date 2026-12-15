"""Decide whether a reviewed workflow may proceed to approval."""

from dataclasses import dataclass

from .workflow_models import (
    ReviewFinding, Severity, TestRunSummary, WorkflowStage, validate_iteration_limit,
)


@dataclass(frozen=True)
class QADecision:
    passed: bool
    reason: str
    next_stage: WorkflowStage
    blocking_findings: list[ReviewFinding]
    corrective_iteration: int


def evaluate_qa_gate(
    test_result: TestRunSummary,
    findings: list[ReviewFinding],
    *,
    corrective_iterations: int,
    max_corrective_iterations: int = 2,
    approved: bool | None = None,
) -> QADecision:
    """Count a new corrective iteration only when dispatching a correction."""
    validate_iteration_limit(max_corrective_iterations)
    if type(corrective_iterations) is not int or corrective_iterations < 0:
        raise ValueError("Corrective iterations must be a nonnegative integer")
    if approved is not None and type(approved) is not bool:
        raise ValueError("Approval must be boolean or None")
    if not isinstance(test_result, TestRunSummary) or not isinstance(findings, list):
        raise ValueError("Expected a test result and list of findings")
    if not all(isinstance(item, ReviewFinding) for item in findings):
        raise ValueError("Invalid review finding")

    blockers = [item for item in findings if item.severity in (Severity.CRITICAL, Severity.HIGH)]
    reasons = []
    if not test_result.passed:
        reasons.append("Tests failed")
    if approved is False:
        reasons.append("Approval rejected")
    if blockers:
        reasons.append("Critical or high severity findings")
    if not reasons:
        return QADecision(True, "QA passed", WorkflowStage.APPROVAL, [], corrective_iterations)

    if corrective_iterations < max_corrective_iterations:
        stage = WorkflowStage.CORRECTION
        corrective_iterations += 1
    else:
        stage = WorkflowStage.FAILURE
        reasons.append("Corrective iteration limit reached")
    return QADecision(False, ". ".join(reasons), stage, blockers, corrective_iterations)
