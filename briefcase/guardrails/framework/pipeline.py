"""Ordered evaluation chain across several guardrails.

Part of :mod:`briefcase.guardrails.framework`, which re-exports every name
defined here.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum
from typing import (
    Any,
    Dict,
    List,
    Optional,
)

from briefcase._logging import get_logger
from briefcase.guardrails._types import (
    Effect,
    EvalRequest,
    EvalResult,
    Explanation,
)
from briefcase.guardrails.framework.env import (
    BaseGuardrailEnv,
    GuardrailEnv,
)
from briefcase.guardrails.framework.spaces import (
    PolicySpace,
    SpaceAlgebra,
    SpaceBound,
)

logger = get_logger(__name__)


# ============================================================================
# 11. PIPELINE — Ordered evaluation chain (ASGI middleware pattern)
# ============================================================================
#
# While GuardrailWrapper composes transformations around a SINGLE env,
# Pipeline chains MULTIPLE envs in sequence. This is the guardrail
# equivalent of ASGI middleware or Unix pipes.
#
# Pipeline answers: "Evaluate this request against guardrails A, B, C
# in order. Stop on first deny (or collect all results)."
#

class PipelineMode(str, Enum):
    """How the pipeline handles multiple results."""
    FIRST_DENY = "first_deny"     # short-circuit on first DENY (default)
    ALL = "all"                   # evaluate all, return list
    MAJORITY = "majority"         # majority vote (for ensemble evaluation)


@dataclass
class PipelineResult:
    """Result of a pipeline evaluation."""
    final_effect: Effect
    individual_results: List[EvalResult]
    short_circuited: bool = False
    eval_time_ms: float = 0.0

    @property
    def is_allowed(self) -> bool:
        return self.final_effect == Effect.ALLOW


class GuardrailPipeline:
    """Ordered evaluation chain — evaluates request against N envs.

    Like ASGI middleware or Unix pipes: request flows through each
    guardrail in order. Configurable short-circuit and aggregation.

    Usage:
        pipeline = GuardrailPipeline([rbac_env, abac_env, phi_env])
        result = pipeline.evaluate(request)

        # With wrappers on individual stages:
        pipeline = GuardrailPipeline([
            CacheWrapper(rbac_env),
            TimeoutWrapper(abac_env, max_ms=10.0),
            DenyByDefaultWrapper(phi_env),
        ])

    A stage that raises is treated as a DENY by default (fail closed), with
    the error recorded on that stage's result; pass ``on_error="raise"`` to
    propagate instead.

    Why this exists:
        GuardrailWrapper transforms a single env. Pipeline sequences
        multiple envs. These compose: you can wrap a Pipeline, or put
        wrapped envs into a Pipeline.
    """

    def __init__(
        self,
        stages: List[GuardrailEnv],
        mode: PipelineMode = PipelineMode.FIRST_DENY,
        name: str = "pipeline",
        on_error: str = "deny",
    ):
        """
        Args:
            stages: Guardrails to evaluate, in order.
            mode: How stage results combine (see :class:`PipelineMode`).
            name: Pipeline name.
            on_error: What a stage that raises contributes. ``"deny"``
                (default) fails closed: the stage counts as a DENY whose
                result records the error (``metadata["error"]`` is True).
                ``"raise"`` propagates the exception to the caller.
        """
        if on_error not in ("deny", "raise"):
            raise ValueError(f"on_error must be 'deny' or 'raise', got {on_error!r}")
        self._stages = stages
        self._mode = mode
        self._name = name
        self._on_error = on_error

    @property
    def name(self) -> str:
        return self._name

    @property
    def stages(self) -> List[GuardrailEnv]:
        return list(self._stages)

    def evaluate(self, request: EvalRequest) -> PipelineResult:
        """Evaluate request through all pipeline stages."""
        start = time.monotonic()
        results: List[EvalResult] = []

        for index, stage in enumerate(self._stages):
            try:
                result = stage.evaluate(request)
            except Exception as exc:
                if self._on_error == "raise":
                    raise
                # Fail closed: a guardrail that could not decide denies.
                stage_name = str(getattr(stage, "name", type(stage).__name__))
                logger.warning(
                    "Pipeline %s: stage %d (%s) raised %s; denying",
                    self._name, index, stage_name, type(exc).__name__,
                )
                result = EvalResult(
                    effect=Effect.DENY,
                    guardrail_name=stage_name,
                    reason=f"Stage error (fail closed): {type(exc).__name__}: {exc}",
                    eval_time_ms=(time.monotonic() - start) * 1000.0,
                    metadata={
                        "error": True,
                        "exception": str(exc),
                        "exception_type": type(exc).__name__,
                        "stage_index": index,
                    },
                )
            results.append(result)

            if self._mode == PipelineMode.FIRST_DENY and result.effect == Effect.DENY:
                elapsed = (time.monotonic() - start) * 1000.0
                return PipelineResult(
                    final_effect=Effect.DENY,
                    individual_results=results,
                    short_circuited=True,
                    eval_time_ms=elapsed,
                )

        elapsed = (time.monotonic() - start) * 1000.0

        if self._mode == PipelineMode.MAJORITY:
            allow_count = sum(1 for r in results if r.effect == Effect.ALLOW)
            final = Effect.ALLOW if allow_count > len(results) / 2 else Effect.DENY
        else:
            # ALL or FIRST_DENY (no deny found): final is ALLOW if all allow
            has_deny = any(r.effect == Effect.DENY for r in results)
            final = Effect.DENY if has_deny else Effect.ALLOW

        return PipelineResult(
            final_effect=final,
            individual_results=results,
            short_circuited=False,
            eval_time_ms=elapsed,
        )

    def as_guardrail(self) -> "PipelineGuardrail":
        """This pipeline as a single guardrail whose ``evaluate`` returns an
        :class:`EvalResult`, for anything that takes one guardrail, such as
        :class:`~briefcase.integrations.gym.GuardrailGymEnv`."""
        return PipelineGuardrail(self)

    def check_compatibility(self) -> bool:
        """Verify all pipeline stages have compatible request spaces."""
        if len(self._stages) < 2:
            return True
        for i in range(len(self._stages) - 1):
            if not SpaceAlgebra.is_compatible(
                self._stages[i].request_space,
                self._stages[i + 1].request_space,
            ):
                return False
        return True


class PipelineGuardrail(BaseGuardrailEnv):
    """A :class:`GuardrailPipeline` behind the single-guardrail interface.

    ``evaluate`` returns the result of the stage that decided: the first DENY
    when the pipeline denies (the stage's own result, error results included),
    otherwise an ALLOW named after the pipeline. A MAJORITY deny with no
    denying stage gets a DENY named after the pipeline. Every result carries
    ``metadata["pipeline"]`` with the mode, whether it short-circuited and each
    evaluated stage's ``[name, effect]`` and ``decided_by``, the deciding
    stage's index (``None`` for a result made by the pipeline). ``explain``
    asks that stage. ``request_space`` takes agents, actions and resources from
    every stage, and for each context attribute the tightest bound any stage
    declares, since every stage evaluates the request. When stages declare
    bounds that do not overlap, the attribute spans all of them. The bound is
    ``int`` only when every stage declaring it says ``int``.
    """

    def __init__(self, pipeline: GuardrailPipeline):
        self.pipeline = pipeline
        self._name = pipeline.name
        self._request_space = _pipeline_space([stage.request_space for stage in pipeline.stages])

    def evaluate(self, request: EvalRequest) -> EvalResult:
        """Apply the guardrail to a request and return the evaluation result."""
        outcome = self.pipeline.evaluate(request)
        summary: Dict[str, Any] = {
            "name": self.pipeline.name,
            "mode": PipelineMode(self.pipeline._mode).value,
            "short_circuited": outcome.short_circuited,
            "stages": [[r.guardrail_name, r.effect.value] for r in outcome.individual_results],
        }
        decider: Optional[EvalResult] = None
        decided_by: Optional[int] = None
        if outcome.final_effect == Effect.DENY:
            decided_by = next((i for i, r in enumerate(outcome.individual_results) if r.effect == Effect.DENY),
                              None)
            if decided_by is not None:
                decider = outcome.individual_results[decided_by]
        summary["decided_by"] = decided_by
        if decider is None:
            reason = ("majority of stages did not allow" if outcome.final_effect == Effect.DENY
                      else f"all {len(outcome.individual_results)} stages allowed"
                      if self.pipeline._mode != PipelineMode.MAJORITY else "majority of stages allowed")
            decider = EvalResult(effect=outcome.final_effect, guardrail_name=self.pipeline.name,
                                 reason=reason, eval_time_ms=outcome.eval_time_ms)
        metadata = dict(decider.metadata)
        if "pipeline" in metadata:  # a nested pipeline decided: keep its own summary for its explain
            summary["stage_pipeline"] = metadata["pipeline"]
        metadata["pipeline"] = summary
        return EvalResult(
            effect=decider.effect, guardrail_name=decider.guardrail_name, reason=decider.reason,
            policy_id=decider.policy_id, lakefs_sha=decider.lakefs_sha,
            eval_time_ms=outcome.eval_time_ms, metadata=metadata,
        )

    def explain(self, result: EvalResult) -> Explanation:
        summary = result.metadata.get("pipeline") or {}
        index = summary.get("decided_by")
        if isinstance(index, int) and 0 <= index < len(self.pipeline.stages):
            stage = self.pipeline.stages[index]
            if hasattr(stage, "explain"):
                metadata = {k: v for k, v in result.metadata.items() if k != "pipeline"}
                if "stage_pipeline" in summary:
                    metadata["pipeline"] = summary["stage_pipeline"]
                return stage.explain(EvalResult(
                    effect=result.effect, guardrail_name=result.guardrail_name, reason=result.reason,
                    policy_id=result.policy_id, lakefs_sha=result.lakefs_sha,
                    eval_time_ms=result.eval_time_ms, metadata=metadata))
        return super().explain(result)

    def _each_stage(self, method: str, *args: Any) -> None:
        """Call ``method`` on every stage that has it; raise the first error after all ran."""
        first: Optional[BaseException] = None
        for stage in self.pipeline.stages:
            fn = getattr(stage, method, None)
            if callable(fn):
                try:
                    fn(*args)
                except Exception as exc:  # noqa: BLE001 - re-raised below once every stage ran
                    first = first or exc
        if first is not None:
            raise first

    def reset(self, config: Optional[Dict[str, Any]] = None) -> None:
        """Reset evaluation state before the next run."""
        self._each_stage("reset", config)

    def close(self) -> None:
        """End use of this environment and release its resources."""
        self._each_stage("close")


def _pipeline_space(spaces: List[PolicySpace]) -> PolicySpace:
    if not spaces:
        return PolicySpace()

    def either(lists: List[List[str]]) -> List[str]:
        # Every stage's listed values, so samplers and gym vocabularies keep them all.
        return sorted({x for items in lists for x in items})

    schema: Dict[str, SpaceBound] = {}
    declared: Dict[str, List[SpaceBound]] = {}
    for space in spaces:
        for attr, bound in space.context_schema.items():
            declared.setdefault(attr, []).append(bound)
    for attr, bounds in declared.items():
        low, high = max(b.low for b in bounds), min(b.high for b in bounds)
        if low > high:  # no value satisfies every stage: describe the values any stage looks at
            low, high = min(b.low for b in bounds), max(b.high for b in bounds)
        schema[attr] = SpaceBound(low=low, high=high,  # a new bound, never a stage's own object
                                  dtype="int" if all(b.dtype == "int" for b in bounds) else "float")
    return PolicySpace(agents=either([s.agents for s in spaces]), actions=either([s.actions for s in spaces]),
                       resources=either([s.resources for s in spaces]), context_schema=schema)
