import { AsyncLocalStorage } from "node:async_hooks";
import { createHash, randomUUID } from "node:crypto";
import schema from "./workflow_events_v1.json" with { type: "json" };

type Fields = Record<string, unknown>;
export type WorkflowEventKind = keyof typeof schema.kinds;
export interface AttemptIdentity { readonly workflow_id: string; readonly step_id: string; readonly attempt_id: string }
const storage = new AsyncLocalStorage<ExecutionAttempt>();
const maxSize = 65536;

function identifier(value: unknown): string {
  if (typeof value !== "string" || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(value) || /\s/.test(value)) {
    throw new TypeError("Expected an opaque identifier of 1 to 128 URL-safe characters");
  }
  return value;
}
function fields(value: unknown): value is Fields {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
function validate(value: unknown, shape: Record<string, string>): void {
  if (!fields(value) || Object.keys(value).some(key => !Object.hasOwn(shape, key))) {
    throw new TypeError("Unknown workflow event field");
  }
  for (const [key, type] of Object.entries(shape)) {
    if (!Object.hasOwn(value, key)) {
      if (type.endsWith("?")) continue;
      throw new TypeError("Missing workflow event field " + key);
    }
    const item = value[key];
    const rule = type.replace(/\?$/, "");
    if (rule === "id" || (rule === "nullable_id" && item !== null)) identifier(item);
    if (rule === "version" && item !== 1) throw new TypeError("Unsupported workflow event version");
    if (rule === "generation" && (typeof item !== "number" || !Number.isSafeInteger(item) || item < 0)) {
      throw new TypeError("Expected a non-negative integer generation");
    }
    if (rule === "digest" && (typeof item !== "string" || item.length !== 64 || !/^[a-f0-9]+$/.test(item))) {
      throw new TypeError("Expected a lowercase SHA-256 digest");
    }
    if (["parents", "evidence", "ids"].includes(rule)) {
      if (!Array.isArray(item) || item.length > 32 || (rule === "evidence" && !item.length)) {
        throw new TypeError("Invalid workflow event list " + key);
      }
      for (const entry of item) {
        if (rule === "ids") identifier(entry);
        else validate(entry, rule === "evidence" ? schema.evidence : schema.parent);
      }
    }
  }
}

type Reviver = (key: string, value: unknown, context?: { source?: string }) => unknown;
/** Parse JSON as the Python client does: finite numbers and unique object keys only. */
function parseStrict(text: string, reviver?: Reviver): unknown {
  const value: unknown = JSON.parse(text, (key: string, item: unknown, context?: { source?: string }) => {
    if (typeof item === "number" && !Number.isFinite(item)) throw new TypeError("Expected finite JSON numbers");
    return reviver ? reviver(key, item, context) : item;
  });
  // The text is valid JSON here, so a scan of string tokens and brackets tracks every object's keys.
  const keys: (Set<string> | null)[] = [];
  const separator = /\s*:/y;
  for (const token of text.matchAll(/"(?:[^"\\]|\\.)*"|[{}[\]]/gs)) {
    const item = token[0];
    if (item === "{" || item === "[") keys.push(item === "{" ? new Set() : null);
    else if (item === "}" || item === "]") keys.pop();
    else {
      const current = keys.at(-1);
      separator.lastIndex = token.index + item.length;
      if (!current || !separator.test(text)) continue;
      const key = JSON.parse(item) as string;
      if (current.has(key)) throw new TypeError("Duplicate JSON object key");
      current.add(key);
    }
  }
  return value;
}
function finiteDetail(value: unknown): void {
  if (typeof value === "number" && !Number.isFinite(value)) throw new TypeError("Expected finite JSON numbers");
  // JSON.stringify writes every array index, including non-enumerable ones. Object.values skips those.
  if (Array.isArray(value)) {
    for (let index = 0; index < value.length; index += 1) finiteDetail(value[index]);
    return;
  }
  if (value !== null && typeof value === "object") for (const item of Object.values(value)) finiteDetail(item);
}

/** Save payload before delivery, and restore exactly that event after a lost reply. */
export class PreparedEvent {
  readonly payload: string;
  constructor(payload: string) {
    if (typeof payload !== "string" || Buffer.byteLength(payload, "utf8") > maxSize) throw new TypeError("Invalid workflow event payload");
    const data: unknown = parseStrict(payload, (_key: string, value: unknown, context?: { source?: string }) => {
      // JSON.parse converts numbers before validation. Inspect their raw token so a rounded
      // fractional generation cannot become a different, valid integer on restoration.
      if (typeof value === "number" && !/^-?(?:0|[1-9][0-9]*)$/.test(context?.source ?? "")) {
        throw new TypeError("Expected an integer workflow event field");
      }
      return value;
    });
    if (!fields(data) || typeof data.kind !== "string" || !Object.hasOwn(schema.kinds, data.kind)) {
      throw new TypeError("Unsupported workflow event kind");
    }
    validate(data, { ...schema.base, ...schema.kinds[data.kind as WorkflowEventKind] });
    this.payload = payload;
    Object.freeze(this);
  }
  toObject(): Fields { return JSON.parse(this.payload) as Fields; }
}

export class ExecutionAttempt implements AttemptIdentity {
  readonly workflow_id: string;
  readonly step_id: string;
  readonly attempt_id: string;
  constructor(workflowId: string, stepId: string, attemptId: string) {
    this.workflow_id = identifier(workflowId);
    this.step_id = identifier(stepId);
    this.attempt_id = identifier(attemptId);
    Object.freeze(this);
  }
  static start(workflowId: string, stepId: string): ExecutionAttempt {
    return new ExecutionAttempt(workflowId, stepId, randomUUID());
  }
  static fromEvent(event: PreparedEvent): ExecutionAttempt {
    const d = event.toObject();
    return new ExecutionAttempt(identifier(d.workflow_id), identifier(d.step_id), identifier(d.attempt_id));
  }
  prepare(kind: WorkflowEventKind, detail: Fields): PreparedEvent {
    if (Object.keys(detail).some(k => Object.hasOwn(schema.base, k))) {
      throw new TypeError("Workflow event identity fields are assigned by the attempt");
    }
    finiteDetail(detail);
    return new PreparedEvent(JSON.stringify({ version: 1, kind, event_id: randomUUID(), workflow_id: this.workflow_id,
      step_id: this.step_id, attempt_id: this.attempt_id, ...detail }));
  }
  offer(recipientId: string, parents?: readonly { artifact_ref: string; artifact_revision: string; receipt_id: string }[]): PreparedEvent {
    return this.prepare("offer", { handoff_id: randomUUID(), recipient_id: recipientId,
      ...(parents === undefined ? {} : { parents }) });
  }
  static acknowledge(offer: PreparedEvent): PreparedEvent {
    const data = offer.toObject();
    if (data.kind !== "offer") throw new TypeError("Expected a handoff offer");
    return ExecutionAttempt.fromEvent(offer).prepare("acknowledgement", { handoff_id: data.handoff_id, receipt_id: randomUUID() });
  }
  artifact(artifactRef: string, artifactRevision: string, data: Uint8Array,
    options: { kind?: "artifact" | "result" | "import"; trackerRefs?: readonly string[] } = {}): PreparedEvent {
    return this.prepare(options.kind ?? "artifact", { receipt_id: randomUUID(), artifact_ref: artifactRef,
      artifact_revision: artifactRevision, sha256: createHash("sha256").update(data).digest("hex"),
      ...(options.trackerRefs === undefined ? {} : { tracker_refs: options.trackerRefs }) });
  }
  approveReport(reportRef: string, reportRevision: string, bytes: Uint8Array, expectedGeneration: number): PreparedEvent {
    const report: unknown = parseStrict(new TextDecoder("utf-8", { fatal: true }).decode(bytes),
      (key: string, value: unknown, context?: { source?: string }) => {
        if (key === "version" && value === 1 && context?.source !== "1") {
          // Preserve the key so schema validation can still reject unexpected evidence fields.
          return context?.source ?? null;
        }
        return value;
      });
    if (!fields(report) || report.version !== 1) throw new TypeError("Expected a version 1 report manifest");
    return this.prepare("approval", { expected_generation: expectedGeneration, report_ref: reportRef,
      report_revision: reportRevision, report_sha256: createHash("sha256").update(bytes).digest("hex"),
      selection_event_id: report.selection_event_id, evidence: report.evidence });
  }
  activate<T>(fn: () => T): T { return storage.run(this, fn); }
}
export function currentAttempt(): ExecutionAttempt | undefined { return storage.getStore(); }

export class ReceiptError extends Error {
  constructor(readonly status: number) { super("Workflow service returned HTTP " + status); }
}

export class ReceiptClient {
  readonly #origin: string;
  readonly #token: string;
  readonly #timeout: number;
  constructor(baseUrl = process.env.BRIEFCASE_API_URL, token = process.env.BRIEFCASE_EXPORTER_TOKEN,
    timeoutMs = 15000) {
    if (!baseUrl) throw new TypeError("Configure BRIEFCASE_API_URL with the HTTPS workflow service origin");
    const url = new URL(baseUrl);
    const local = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
    if (url.username || url.password || url.pathname !== "/" || url.search || url.hash ||
        !(url.protocol === "https:" || (url.protocol === "http:" && local))) {
      throw new TypeError("Configure BRIEFCASE_API_URL with the HTTPS workflow service origin");
    }
    if (!token?.trim()) throw new TypeError("Configure BRIEFCASE_EXPORTER_TOKEN");
    this.#origin = url.origin;
    this.#token = token.trim();
    this.#timeout = timeoutMs;
  }
  async #call(method: string, path: string, body?: string | Buffer, contentType = "application/json"): Promise<Fields> {
    const response = await fetch(this.#origin + path, {
      method, redirect: "manual", signal: AbortSignal.timeout(this.#timeout),
      headers: { Authorization: "Bearer " + this.#token, "Content-Type": contentType, Accept: "application/json" },
      ...(body === undefined ? {} : { body: typeof body === "string" ? body : new Uint8Array(body).buffer }),
    });
    if (!response.ok) {
      await response.body?.cancel();
      throw new ReceiptError(response.status);
    }
    const chunks: Buffer[] = [];
    let length = 0;
    if (response.body) {
      const reader = response.body.getReader();
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        length += value.byteLength;
        if (length > 1024 * 1024) {
          await reader.cancel();
          throw new TypeError("Workflow service response exceeds 1 MiB");
        }
        chunks.push(Buffer.from(value));
      }
    }
    const result: unknown = length ? parseStrict(new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks))) : {};
    if (!fields(result)) throw new TypeError("Invalid workflow service response");
    return result;
  }
  send(event: PreparedEvent): Promise<Fields> { return this.#call("POST", "/v1/workflow-events", event.payload); }
  lookup(id: string): Promise<Fields> { return this.#call("GET", "/v1/execution-receipts/" + identifier(id)); }
  verify(id: string): Promise<Fields> { return this.#call("POST", "/v1/execution-receipts/" + identifier(id) + "/verify", "{}"); }
  putObject(ref: string, revision: string, data: Uint8Array): Promise<Fields> {
    return this.#call("PUT", "/v1/evidence-objects/" + identifier(ref) + "/" + identifier(revision),
      Buffer.from(data), "application/octet-stream");
  }
}
