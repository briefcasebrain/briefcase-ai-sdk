"""
Correlation utilities for multi-agent workflows.
"""

from .receipts import ExecutionAttempt, PreparedEvent, ReceiptClient, ReceiptError, current_attempt

try:
    from briefcase.correlation.workflow import (
        briefcase_workflow,
        BriefcaseWorkflowContext,
        get_current_workflow,
    )
    from briefcase.correlation.propagation import (
        TraceContextCarrier,
        inject_trace_context,
        extract_trace_context,
    )
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "briefcase.correlation requires the 'correlation' extra.\n"
        "Install it with: pip install briefcase-ai[correlation]"
    ) from exc

__all__ = [
    "ExecutionAttempt", "PreparedEvent", "ReceiptClient", "ReceiptError", "current_attempt",
    "briefcase_workflow",
    "BriefcaseWorkflowContext",
    "get_current_workflow",
    "TraceContextCarrier",
    "inject_trace_context",
    "extract_trace_context",
]
