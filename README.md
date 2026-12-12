# Briefcase AI SDK

![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)

Record AI decisions, enforce limits before calls and verify the resulting evidence.
Start locally with synthetic data. No Briefcase AI account is required.

## Choose a package

| Task | Install | First example |
| --- | --- | --- |
| Capture Python functions or provider calls | `python -m pip install briefcase-ai` | [Python](#quick-example) |
| Instrument a Node application | `npm install @briefcase-ai/auto` | [Local provider call](js/auto/README.md) |
| Enforce quotas and handle retries | `npm install @briefcase-ai/controls` | [Gateway](js/controls/README.md) |
| Verify records, manage connectors or measure drift | `npm install @briefcase-ai/runtime` | [Runtime](js/runtime/README.md) |
| Estimate costs with native bindings | `npm install @briefcase-ai/native` | [Pricing](bindings/node/README.md) |
| Save snapshots in Rust | `cargo add briefcase-core` | [SQLite](crates/briefcase-core/README.md) |

Node packages require Node.js 26 or newer. The runtime has no root export.
<!-- runtime-paths -->
Import one of `/integrity`, `/lakefs`, `/connectors`, `/connections`, `/connections/testing`, `/drift`, `/trace`.
<!-- /runtime-paths -->

## Quick Example

Use Python 3.9 or newer. If no record appears, configure the destination before the call.

Save as `first_decision.py` and run `python first_decision.py`. This example
records the input and result. Use `capture_content="none"` to exclude their text.

```python
import briefcase

records = briefcase.observe("memory")

@briefcase.capture(decision_type="ticket-classification", async_capture=False)
def classify_ticket(text: str) -> str:
    return "billing"

classify_ticket("My invoice is incorrect")
record = records.records[0]
assert record["outputs"]["result"] == "'billing'"
print(record["decision_type"])
```

Expect `ticket-classification`. Memory records disappear on exit.
To persist the next decision, change the destination to `"runs.jsonl"`
and inspect the file instead of reading `records.records`.

[Build a support agent](https://docs.briefcaseai.org/guides/support-agent/),
[send decisions to the platform](https://docs.briefcaseai.org/connect/platform/) or
[prepare for production](https://docs.briefcaseai.org/guides/production/).

## Capture and delivery

`capture` works immediately — no `briefcase.init()` required. Call `init()` only
when you use the native runtime features (storage backends, snapshots). Without a
call to `briefcase.observe(...)` (or `briefcase.setup(exporter=...)`), `@capture`
calls the function without creating a record.

**Exporters.** `briefcase.observe(...)` accepts `"console"`, `"memory"` (records
collected on `exporter.records`), a `"*.jsonl"` path, an `https://` URL (JSON
batches via the stdlib-only `HTTPExporter`; pass `HTTPExporter(url, token=...)`
for auth), or any `briefcase.exporters.BaseExporter` instance — subclass
`BaseExporter` to ship records to your own backend. The exporter classes are
also importable from the top level (`briefcase.JSONLFileExporter`, …).

**Delivery.** Records are exported on a background thread through a bounded
queue (10,000 records by default; `briefcase.configure_export(...)` tunes the
bound, retries, and timeout). If the exporter cannot keep up, new records are
dropped, counted in `briefcase.export_stats()`, and reported at WARNING. Queued
records are drained at interpreter exit for up to 5 seconds, with no explicit
call; use `briefcase.shutdown(timeout=...)` (or `briefcase.flush()`) to drain
earlier, or before `os._exit`.

A successful HTTP response can include rejected records. Check `HTTPExporter.partial_rejections`
for the count. Use a direct HTTP client when you need the response body. Compare
`accepted`, `duplicates` and `rejected` with the batch size. Keep the original
rows and retry only the corrected records identified by `errors[].index`.

**What gets captured.** `@capture` works on functions, coroutines, generators,
and async generators (a generator emits one record when it finishes, with the
collected chunks as output). Cancelled or timed-out async calls are recorded
with `status: "cancelled"`. Records carry a `schema_version`, plus
`workflow_id` / `trace_id` when a `briefcase.correlation` workflow or an
OpenTelemetry span is active. `capture(sample_rate=0.1)` records a fraction of
calls.

**Content rule.** Briefcase AI records prompt, completion and tool content only
where someone chose to record it. Every automatic path (`briefcase.auto()`
for frameworks and provider SDKs, `briefcase-ai exec`, `connect` and the
receiver, eval records) records none until you opt in with
`capture_content="full"` (or `"hash"`), `--capture-content` / `--keep-content`,
or `BRIEFCASE_CAPTURE_CONTENT=full`. `@capture` on your own function is itself
that choice: it records the function's arguments and return value (pass
`capture_content="hash"` or `"none"` to keep them out).

`import briefcase` does not require the compiled core: the pure-Python surface
(capture, exporters, controls, events, routing) works from a source checkout,
and native-backed names raise a clear `ImportError` only when used.

## Evaluations and RL

Two bridges emit decision records from work that is not a single function call.
Both use the exporter you already configured.

```python
from briefcase.integrations.evals import EvalRun, from_inspect_log, replay

with EvalRun("gsm8k", model="claude-opus-5") as run:   # one eval.case per case,
    run.log_case("q1", inputs=q, outputs=a, passed=a == target)   # one eval.run
print(run.summary()["pass_rate"])

replay(from_inspect_log("logs/2026-08-12_gsm8k.eval"))  # inspect-ai .json/.eval
```

The parsers are stdlib only and never import the eval framework, so a log can be
replayed on a machine that has neither installed. See
[`examples/eval_runs/`](https://github.com/briefcasebrain/briefcase-ai-sdk/tree/main/examples/eval_runs/).

```python
from briefcase.integrations.gym import GuardrailGymEnv, capture_episodes

env = GuardrailGymEnv(guardrail, tasks, injections)  # a guardrail as a gym.Env
env = capture_episodes(env)                          # rl.step / rl.episode records
```

Needs `pip install briefcase-ai[gym]`. See [`examples/rl_gym/`](https://github.com/briefcasebrain/briefcase-ai-sdk/tree/main/examples/rl_gym/).

`capture_episodes` exports on a background thread by default, since step capture
is on the hot path. A script that exits right after `close()` can lose its
records; pass `capture_episodes(env, async_capture=False)` in short runs.
`EvalRun` already defaults to `async_capture=False` for that reason.

## Logging

The library is silent by default (it installs only a `NullHandler`). Turn on
visible logs explicitly:

```python
import briefcase
briefcase.enable_logging("DEBUG")     # or set BRIEFCASE_LOG_LEVEL=DEBUG
```

## Using with AI tools (Cursor, Claude Code, Codex, …)

This repo ships machine-readable usage guidance: [`llms.txt`](https://github.com/briefcasebrain/briefcase-ai-sdk/blob/main/llms.txt) /
[`llms-full.txt`](https://github.com/briefcasebrain/briefcase-ai-sdk/blob/main/llms-full.txt), an [`AGENTS.md`](https://github.com/briefcasebrain/briefcase-ai-sdk/blob/main/AGENTS.md), and copy-paste
editor rules under [`docs/llm/`](https://github.com/briefcasebrain/briefcase-ai-sdk/tree/main/docs/llm/). An MCP server is available via
`pip install briefcase-ai[mcp]` then `briefcase-ai-mcp`.

## Plug-and-play integrations

Connect the coding tools on your machine in one command. Nothing to configure by hand:

```bash
briefcase-ai connect     # detects Claude Code, Codex, Cursor, VS Code Copilot, ...; shows a diff; asks once
briefcase-ai receive     # local OTLP receiver: their telemetry becomes briefcase decision records
```

`connect` writes each tool's telemetry and MCP settings as key-level edits with
a backup, and `briefcase-ai connect --undo` removes exactly what it wrote.
Prompts, responses, tool input, e-mail addresses and host paths are redacted
unless you opt in (`--capture-content` / `--keep-content`). Claude Code and
Cursor work on a bare install; Codex and VS Code Copilot send protobuf, which needs
`pip install 'briefcase-ai[receiver]'`. `briefcase-ai mcp link cursor` prints a
one-click install link for the MCP server. Per-tool details:
[`docs/integrations/`](https://github.com/briefcasebrain/briefcase-ai-sdk/blob/main/docs/integrations/README.md).

## Extras

| Extra | Description |
| --- | --- |
| `replay` | Deterministic replay engine for recorded decisions |
| `drift` | Drift scoring and cost calculation for model outputs |
| `sanitize` | Built-in PII redaction utilities |
| `otel` | OpenTelemetry helpers |
| `storage` | Rust-backed SQLite storage engine |
| `validate` | Prompt validation engine |
| `guardrails` | Guardrail framework, wrappers, and registries |
| `rag` | Versioned embedding pipeline and instrumented retrieval |
| `rag-chroma` / `rag-pinecone` / `rag-weaviate` | Vector-store adapters (each adds its client) |
| `correlation` | Workflow and trace correlation helpers |
| `external` | External data snapshot tracking |
| `events` | Structured event type and emitter interface |
| `kafka` / `webhook` / `gcp-logging` | Event transports and the Cloud Logging exporter (webhook is stdlib) |
| `routing` | Router protocol, agent router, versioned policy registry |
| `opa` | OPA HTTP router with cached decisions and internal-router fallback (adds `httpx`) |
| `lakefs` | lakeFS versioned storage client, branch manager, lineage, staged commits |
| `vcs` | VCS client base protocol plus DVC, Nessie, Pachyderm, ArtiVC, DuckLake, Iceberg, and git-LFS adapters |
| `vcs-dvc` / `vcs-pachyderm` / `vcs-ducklake` / `vcs-iceberg` | Per-provider VCS clients (the rest are HTTP/subprocess based) |
| `gym` | Gymnasium bridge: guardrail env adapter and RL episode capture |
| `evals` | Eval-harness bridge: `EvalRun` logger, inspect-ai / lm-eval parsers (adds `zstandard` for `.eval` archives on Python < 3.14) |
| `bitemporal` | Bitemporal evidence store, as-of views, append-only corrections |
| `bitemporal-iceberg` | pyiceberg-backed bitemporal store (any supported catalog) |
| `bitemporal-glue` | AWS Glue catalog auth for the Iceberg backend (adds `boto3`) |
| `kdb` | kdb+ bitemporal backend (adds KX-licensed `pykx`; excluded from `all`) |
| `compliance` | Examiner bundles joining decision, evidence, and policy version |
| `compliance-kms` | KMS-signed examiner bundles against your own AWS KMS key (adds `boto3`) |
| `controls` | Gateway, quota, throttle classification, and retry (no extra dependencies) |
| `integrity` | Tamper-evident hash chains, canonical JSON, Ed25519 signing over digests and JSON manifests (signing adds `pynacl`) |
| `langchain` / `crewai` / `llamaindex` / `autogen` / `ag2` / `pageindex` / `openai-agents` | Framework auto-instrumentation via `briefcase.auto` (each adds its framework) |
| `mcp` | MCP server (`briefcase-ai-mcp`) exposing the SDK to AI agents |
| `run` | gRPC client for the `briefcase-ai` evaluation-run CLI (adds `grpcio`, `grpcio-reflection`, `protobuf`) |
| `engine` | gRPC client for `briefcase-ai engine`, `graph` and `env` against the licensed Briefcase AI engine (adds `grpcio`, `protobuf`, `cryptography`; Briefcase AI operates the proprietary engine) |
| `receiver` | OTLP/protobuf decoding for `briefcase-ai receive` (adds `opentelemetry-proto`; OTLP/JSON needs no extra) |
| `budgets-redis` / `budgets-postgres` / `budgets-mysql` | Shared stores for `briefcase.budgets` (each adds its client: `redis`, `psycopg`, `pymysql`) |
| `dev` | Dev tooling: pytest, mypy, flake8, moto (not part of `all`) |
| `all` | Installs every optional extra listed above except `kdb` and `dev` |

Most features are native- or pure-Python-backed and ship with the base package.
These extras are convenience groupings that pull in **no** additional
dependencies: `replay`, `drift`, `sanitize`, `storage`, `validate`,
`guardrails`, `rag`, `correlation`, `external`, `events`, `webhook`, `routing`,
`vcs`, `bitemporal`, `compliance`, and `controls`. The extras that install
third-party packages are `otel`, `kafka`, `gcp-logging`, `opa`, `lakefs`,
`rag-chroma`, `rag-pinecone`, `rag-weaviate`, `vcs-dvc`, `vcs-pachyderm`,
`vcs-ducklake`, `vcs-iceberg`, `gym`, `evals`, `bitemporal-iceberg`,
`bitemporal-glue`, `kdb`, `compliance-kms`, `integrity`, `langchain`, `crewai`,
`llamaindex`, `autogen`, `ag2`, `pageindex`, `openai-agents`, `mcp`, `run`,
`engine`, `receiver`, `budgets-redis`, `budgets-postgres`, and `budgets-mysql`.
`all` installs every one of those except `kdb`; `dev` is the test tooling and is
not part of `all`.

## Managed platform

The free SDK captures decisions, enforces controls, and supports local replay and storage on your own infrastructure. The proprietary engine runs in Briefcase AI’s managed service. A paid entitlement grants access to the service. Engine binaries and images stay with Briefcase AI.

![Free SDK capture and optional managed engine access](docs/features/managed-engine.svg)

Request [managed engine access](https://observe.briefcasebrain.io/engine). If you previously installed a local engine, follow the [migration guide](docs/features/engine.md) before stopping it.

## Telemetry

The SDK can report anonymous usage metrics (SDK version, OS, architecture, backend
type) to help prioritize development. **No personal data or decision content is ever
collected.** Telemetry is only transmitted when a collection endpoint is configured
via `BRIEFCASE_API_URL` (it defaults to `localhost`, i.e. a no-op), and you can
disable it entirely at any time:

```bash
export BRIEFCASE_TELEMETRY=0   # also accepts: false, no, off (case-insensitive)
```

## Links

- Docs: [briefcaseai.io](https://briefcaseai.io)
- GitHub: [github.com/briefcasebrain/briefcase-ai-sdk](https://github.com/briefcasebrain/briefcase-ai-sdk)
- Contributing: [CONTRIBUTING.md](https://github.com/briefcasebrain/briefcase-ai-sdk/blob/main/CONTRIBUTING.md)
