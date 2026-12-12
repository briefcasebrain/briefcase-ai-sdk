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

type ScanMode = { integers?: boolean; versionTokens?: string[] };
const structure = /"(?:[^"\\]|\\.)*"|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?|[{}[\]]|true|false|null/g;
/** Parse JSON as the Python client does: finite numbers and unique object keys only. */
function parseStrict(text: string, mode?: ScanMode): unknown {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch (error) {
    if (error instanceof SyntaxError) throw new SyntaxError("Invalid JSON");
    throw error;
  }
  const pending: unknown[] = [value];
  while (pending.length) {
    const item = pending.pop();
    if (typeof item === "number") {
      if (!Number.isFinite(item)) throw new TypeError("Expected finite JSON numbers");
      continue;
    }
    if (Array.isArray(item)) {
      for (let index = item.length - 1; index >= 0; index -= 1) pending.push(item[index]);
    } else if (item !== null && typeof item === "object") {
      for (const child of Object.values(item)) pending.push(child);
    }
  }
  scanStructure(text, mode);
  if (mode?.versionTokens) applyVersionTokens(value, mode.versionTokens);
  return value;
}
function scanStructure(text: string, mode?: ScanMode): void {
  const keys: ({ names: Set<string> } | null)[] = [];
  const separator = /\s*:/y;
  let pendingKey: string | null = null;
  structure.lastIndex = 0;
  for (const token of text.matchAll(structure)) {
    const item = token[0];
    if (item === "{" || item === "[") {
      keys.push(item === "{" ? { names: new Set() } : null);
      pendingKey = null;
    } else if (item === "}" || item === "]") {
      keys.pop();
      pendingKey = null;
    } else if (item.startsWith('"')) {
      const current = keys.at(-1);
      separator.lastIndex = token.index + item.length;
      if (!current || !separator.test(text)) {
        pendingKey = null;
        continue;
      }
      const key = JSON.parse(item) as string;
      if (current.names.has(key)) throw new TypeError("Duplicate JSON object key");
      current.names.add(key);
      pendingKey = key;
    } else if (item === "true" || item === "false" || item === "null") {
      pendingKey = null;
    } else {
      if (mode?.integers && !/^-?(?:0|[1-9][0-9]*)$/.test(item)) {
        throw new TypeError("Expected an integer workflow event field");
      }
      if (mode?.versionTokens && pendingKey === "version" && keys.length === 1) mode.versionTokens.push(item);
      pendingKey = null;
    }
  }
}
function applyVersionTokens(value: unknown, tokens: string[]): void {
  const token = tokens[0];
  if (token !== undefined && token !== "1" && fields(value) && value.version === 1) value.version = token;
}
function finiteDetail(value: unknown): void {
  const pending: unknown[] = [value];
  while (pending.length) {
    let item = pending.pop();
    if (item !== null && typeof item === "object" && typeof (item as { toJSON?: unknown }).toJSON === "function") {
      item = (item as { toJSON: () => unknown }).toJSON();
    }
    if (item instanceof Number) item = item.valueOf();
    if (typeof item === "number") {
      if (!Number.isFinite(item)) throw new TypeError("Expected finite JSON numbers");
      continue;
    }
    // JSON.stringify writes every array index, including non-enumerable ones.
    if (Array.isArray(item)) {
      for (let index = item.length - 1; index >= 0; index -= 1) pending.push(item[index]);
    } else if (item !== null && typeof item === "object") {
      for (const child of Object.values(item)) pending.push(child);
    }
  }
}

/** Save payload before delivery, and restore exactly that event after a lost reply. */
export class PreparedEvent {
  readonly payload: string;
  constructor(payload: string) {
    if (typeof payload !== "string" || Buffer.byteLength(payload, "utf8") > maxSize) throw new TypeError("Invalid workflow event payload");
    const data: unknown = parseStrict(payload, { integers: true });
    if (!fields(data) || typeof data.kind !== "string" || !Object.hasOwn(schema.kinds, data.kind)) {
      throw new TypeError("Unsupported workflow event kind");
    }
    validate(data, { ...schema.base, ...schema.kinds[data.kind as WorkflowEventKind] });
    this.payload = payload;
    Object.freeze(this);
  }
  /** Decode the saved JSON payload into a new object. */
  toObject(): Fields { return JSON.parse(this.payload) as Fields; }
}

/** Group events by workflow, step and attempt. Reuse the prepared event for redelivery. */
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
  /** Start a workflow attempt with the supplied identity. */
  static start(workflowId: string, stepId: string): ExecutionAttempt {
    return new ExecutionAttempt(workflowId, stepId, randomUUID());
  }
  /** Recover attempt identifiers from the supplied workflow event. */
  static fromEvent(event: PreparedEvent): ExecutionAttempt {
    const d = event.toObject();
    return new ExecutionAttempt(identifier(d.workflow_id), identifier(d.step_id), identifier(d.attempt_id));
  }
  /** Build a reusable event payload before making a delivery attempt. */
  prepare(kind: WorkflowEventKind, detail: Fields): PreparedEvent {
    if (Object.keys(detail).some(k => Object.hasOwn(schema.base, k))) {
      throw new TypeError("Workflow event identity fields are assigned by the attempt");
    }
    finiteDetail(detail);
    return new PreparedEvent(JSON.stringify({ version: 1, kind, event_id: randomUUID(), workflow_id: this.workflow_id,
      step_id: this.step_id, attempt_id: this.attempt_id, ...detail }));
  }
  /** Prepare an offer to hand an artifact to the next step. */
  offer(recipientId: string, parents?: readonly { artifact_ref: string; artifact_revision: string; receipt_id: string }[]): PreparedEvent {
    return this.prepare("offer", { handoff_id: randomUUID(), recipient_id: recipientId,
      ...(parents === undefined ? {} : { parents }) });
  }
  /** Build an acknowledgement for an offered artifact. */
  static acknowledge(offer: PreparedEvent): PreparedEvent {
    const data = offer.toObject();
    if (data.kind !== "offer") throw new TypeError("Expected a handoff offer");
    return ExecutionAttempt.fromEvent(offer).prepare("acknowledgement", { handoff_id: data.handoff_id, receipt_id: randomUUID() });
  }
  /** Prepare an artifact event tied to this attempt. */
  artifact(artifactRef: string, artifactRevision: string, data: Uint8Array,
    options: { kind?: "artifact" | "result" | "import"; trackerRefs?: readonly string[] } = {}): PreparedEvent {
    return this.prepare(options.kind ?? "artifact", { receipt_id: randomUUID(), artifact_ref: artifactRef,
      artifact_revision: artifactRevision, sha256: createHash("sha256").update(data).digest("hex"),
      ...(options.trackerRefs === undefined ? {} : { tracker_refs: options.trackerRefs }) });
  }
  /** Prepare the approval event for a report. */
  approveReport(reportRef: string, reportRevision: string, bytes: Uint8Array, expectedGeneration: number): PreparedEvent {
    const versionTokens: string[] = [];
    const report: unknown = parseStrict(new TextDecoder("utf-8", { fatal: true }).decode(bytes), { versionTokens });
    if (!fields(report) || report.version !== 1) throw new TypeError("Expected a version 1 report manifest");
    return this.prepare("approval", { expected_generation: expectedGeneration, report_ref: reportRef,
      report_revision: reportRevision, report_sha256: createHash("sha256").update(bytes).digest("hex"),
      selection_event_id: report.selection_event_id, evidence: report.evidence });
  }
  /** Run the callback with this attempt as the active context. */
  activate<T>(fn: () => T): T { return storage.run(this, fn); }
}
/** Read the attempt associated with the active execution context. */
export function currentAttempt(): ExecutionAttempt | undefined { return storage.getStore(); }

/** A receipt operation failed. Check the failure code before retrying. */
export class ReceiptError extends Error {
  constructor(readonly status: number) { super("Workflow service returned HTTP " + status); }
}

/** Exchange prepared workflow events and evidence objects with a receipt service. */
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
  /** Send the prepared request and await its response. */
  send(event: PreparedEvent): Promise<Fields> { return this.#call("POST", "/v1/workflow-events", event.payload); }
  /** Look up the receipt for a previously submitted event. */
  lookup(id: string): Promise<Fields> { return this.#call("GET", "/v1/execution-receipts/" + identifier(id)); }
  /** Check the supplied evidence against the receipt service. */
  verify(id: string): Promise<Fields> { return this.#call("POST", "/v1/execution-receipts/" + identifier(id) + "/verify", "{}"); }
  /** Upload the evidence object and return its reference. */
  putObject(ref: string, revision: string, data: Uint8Array): Promise<Fields> {
    return this.#call("PUT", "/v1/evidence-objects/" + identifier(ref) + "/" + identifier(revision),
      Buffer.from(data), "application/octet-stream");
  }
}
