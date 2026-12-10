### Added
- `GuardrailPipeline.as_guardrail()` returns a `PipelineGuardrail`, a single guardrail whose `evaluate` returns the deciding stage's `EvalResult` with `metadata["pipeline"]` (mode, short-circuit, each stage's effect). A pipeline can now go where one guardrail is expected, such as `GuardrailGymEnv`, which raised `AttributeError` on a `PipelineResult`.
