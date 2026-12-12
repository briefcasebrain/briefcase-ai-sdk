"""Inspect the installed wheel, including native classes. Run outside the SDK import path."""

import importlib
import inspect
import json
import re
import sys
from pathlib import Path

MODULES = (
    "briefcase auto bitemporal compliance controls correlation cost drift events exporters "
    "external guardrails integrity mcp otel rag replay routing sanitize storage validation "
    "integrations.evals integrations.gym integrations.vcs"
).split()


# Some getters have annotations but no docstring in the released wheel.
PROPERTY_HELP = {
    "DecisionSnapshot.error": "Error message if the recorded call failed.",
    "DecisionSnapshot.error_type": "Type of error raised by the recorded call, if any.",
    "DecisionSnapshot.inputs": "Inputs recorded for the call.",
    "DecisionSnapshot.outputs": "Outputs recorded for the call.",
    "DecisionSnapshot.execution_time_ms": "Elapsed time in milliseconds, when recorded.",
    "DecisionSnapshot.snapshot_id": "Identifier used to retrieve this decision.",
    "DecisionSnapshot.function_name": "Name of the recorded function.",
    "DecisionSnapshot.module_name": "Module containing the function, when recorded.",
    "DecisionSnapshot.tags": "Tags attached to the decision.",
    "ExecutionContext.environment_variables": "Environment variables included in the recorded context.",
    "ExecutionContext.dependencies": "Dependencies recorded with the execution context.",
    "ExecutionContext.random_seed": "Random seed used for the execution, if supplied.",
    "ExecutionContext.runtime_version": "Version of the runtime, if supplied.",
    "ModelParameters.model_name": "Name of the model used for the decision.",
    "ModelParameters.parameters": "Model settings recorded for this decision.",
    "ModelParameters.provider": "Model provider, if supplied.",
    "Output.confidence": "Confidence assigned to the output, if supplied.",
    "Snapshot.decisions": "Decision records in this snapshot.",
    "Snapshot.snapshot_type": "Kind of snapshot stored.",
    "ReplayStats.success_rate": "Successful replays divided by total replays, or zero for an empty set.",
    "ReplayStats.average_execution_time_ms": "Average execution time in milliseconds.",
    "ReplayStats.total_execution_time_ms": "Combined execution time in milliseconds.",
    "DriftMetrics.consensus_confidence": "Confidence in the consensus output (high, medium, low or none).",
    "ReplayResult.outputs_match": (
        "Whether the replay matched the recorded "
        "output. Check status first because pending replays also return False."
    ),
    "BudgetStatus.status": "Budget alert level (ok, warning, critical or exceeded).",
    "BudgetStatus.percent_used": "Percentage of the budget spent, capped at 100. Half the budget returns 50.0.",
    "BudgetStatus.remaining_budget": (
        "Budget limit minus spend in US "
        "dollars. A negative amount indicates overspending."
    ),
    "BudgetStatus.budget_limit": "Budget in US dollars supplied to check_budget.",
    "BudgetStatus.current_spend": "Spend in US dollars supplied to check_budget.",
    "CostEstimate.cost_per_token": (
        "Total cost divided by the combined "
        "input and output token count, or zero for no tokens."
    ),
    "CostEstimate.input_tokens": "Number of input tokens used in the estimate.",
    "CostEstimate.output_tokens": "Number of output tokens used in the estimate.",
    "DriftMetrics.agreement_rate": "Fraction of outputs in the largest group of similar responses.",
    "DriftMetrics.consistency_score": "Average similarity across pairs of outputs.",
    "DriftMetrics.drift_score": "One minus the consistency score. Higher values indicate greater variation.",
    "DriftMetrics.outliers": "Indices of outputs that differ substantially from the consensus.",
    "ReplayStats.successful_replays": "Replays that produced a verdict, including mismatches.",
    "ReplayStats.failed_replays": "Replays that returned an error.",
    "Redaction.start_position": "Byte offset where the original match begins.",
    "Redaction.original_length": "Length of the original match in bytes.",
    "Redaction.end_position": "Start offset plus the length of the replacement marker in bytes.",
    "SanitizationResult.redactions": "Details of each match replaced in the text.",
    "SanitizationResult.has_redactions": "True if the sanitizer replaced at least one match.",
    "Sanitizer.enabled": "True when the sanitizer is enabled.",
    "BudgetStatus.alert_message": "Message describing the current budget alert.",
    **{
        f"{owner}.{member}": f"{label} for this {owner.lower()}."
        for owner in ("Input", "Output")
        for member, label in (("name", "Name"), ("data_type", "Recorded data type"), ("value", "Recorded value"))
    },
    "OTelExporter.protocol": "Protocol selected for span delivery.",
    "OTelExporter.span_exporter": "Underlying exporter that receives the generated spans.",
    "AsOfView.transaction_time": "Cutoff for when the store learned a fact.",
    "AsOfView.valid_time": "Point in time at which a fact must be valid.",
    "AuditWrapper.audit_log": "Copy of the retained request and result pairs.",
    "EvalResult.is_allowed": "True when the evaluation effect is ALLOW.",
    "GuardrailPipeline.stages": "Copy of the stages in execution order.",
    "PipelineResult.is_allowed": "True when the final pipeline effect is ALLOW.",
    "SamplingWrapper.skip_effect": "Effect returned for a request skipped by the sampler.",
    "VectorGuardrailEnv.max_workers": "Worker limit for concurrent evaluations.",
    "VectorGuardrailEnv.num_envs": "Number of environments in the vector.",
    "ViolationModeWrapper.violation_mode": "Mode used to handle violations.",
    "PolicyRegistry.store": "Bitemporal store that holds the policy versions.",
    "ValidationReport.has_errors": "True if validation reported at least one error.",
    "ValidationReport.has_warnings": "True if validation reported at least one warning.",
}


def describe(value):
    try:
        signature = str(inspect.signature(value)) if callable(value) else ""
    except (TypeError, ValueError):
        signature = getattr(value, "__text_signature__", "") or ""
    signature = re.sub(r"<object object at 0x[0-9a-fA-F]+>", "<from environment>", signature)
    signature = re.sub(r" at 0x[0-9a-fA-F]+>", ">", signature)
    summary = (inspect.getdoc(value) or "").split("\n\n")[0] if callable(value) else ""
    return signature, re.sub(r" at 0x[0-9a-fA-F]+>", ">", " ".join(summary.split()))


def inventory():
    for suffix in MODULES:
        name = suffix if suffix == "briefcase" else "briefcase." + suffix
        module = importlib.import_module(name)
        page = suffix.split(".")[-1]
        exports = getattr(module, "__all__", None)
        if exports is None:
            exports = [
                k
                for k, v in vars(module).items()
                if not k.startswith("_") and (suffix != "auto" or getattr(v, "__module__", None) == name)
            ]
        for key in sorted(exports):
            value = getattr(module, key)
            entries = [(key, value, "class" if inspect.isclass(value) else "function" if callable(value) else "value")]
            if inspect.isclass(value):
                for member in sorted(vars(value)):
                    if member.startswith("_"):
                        continue
                    descriptor = vars(value)[member]
                    if isinstance(descriptor, property) and descriptor.fget is not None:
                        entries.append((f"{key}.{member}", descriptor.fget, "property"))
                        continue
                    if inspect.isgetsetdescriptor(descriptor):
                        entries.append((f"{key}.{member}", descriptor, "property"))
                        continue
                    child = getattr(value, member)
                    if callable(child) and not inspect.isclass(child):
                        entries.append((f"{key}.{member}", child, "method"))
            for symbol, obj, kind in entries:
                signature, summary = describe(obj)
                if inspect.isgetsetdescriptor(obj):
                    # PyO3 exposes the getter docstring but no Python signature.
                    # The docs generator resolves the return type from the binding.
                    description = " ".join((inspect.getdoc(obj) or "").split())
                    description = re.sub(r"^Get (.*)", lambda m: m[1][0].upper() + m[1][1:], description)
                    summary = PROPERTY_HELP.get(symbol, description).rstrip(".")
                    if not summary:
                        raise ValueError(f"Missing native property description for {symbol}")
                    summary += "."
                elif kind == "property":
                    if not summary and name == "briefcase.guardrails":
                        summary = {
                            "name": "Name of the guardrail environment.",
                            "request_space": "Space of requests accepted by this environment.",
                        }.get(symbol.split(".")[-1], "")
                    summary = summary or PROPERTY_HELP.get(symbol, "")
                    result = inspect.signature(obj).return_annotation
                    signature = (
                        "" if result is inspect.Signature.empty else ": " + inspect.formatannotation(result).strip("'")
                    )
                if symbol == "GatewayConfig.clock" and not summary:
                    summary = "Clock callback used by the gateway. Defaults to the current UTC time."
                try:
                    source = inspect.getsourcefile(obj)
                    line = inspect.getsourcelines(obj)[1]
                except (OSError, TypeError):
                    source, line = None, None
                location = (
                    "briefcase/" + source.rsplit("/briefcase/", 1)[1] + f"#{line}"
                    if source and "/briefcase/" in source
                    else name + "." + symbol
                )
                yield dict(
                    package="briefcase-ai",
                    entry=name,
                    symbol=symbol,
                    kind=kind,
                    location=location,
                    signature=signature,
                    summary=summary,
                    url=f"/api/python/{page}/",
                    example=f"python/{page}",
                    status="documented" if summary else "signature-only",
                )


if __name__ == "__main__":
    rows = list(inventory())
    Path(sys.argv[1]).write_text(json.dumps(rows, sort_keys=True, ensure_ascii=False, indent=2) + "\n")
    print(f"Python: {len(rows)} entries in {len(MODULES)} modules")
