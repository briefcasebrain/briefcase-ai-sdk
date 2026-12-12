import { createHash, createHmac, randomBytes, randomUUID, timingSafeEqual } from "node:crypto";
import { deserialize, serialize } from "node:v8";

import { createAesGcmEnvelope } from "../connectors/index.js";
import { canonicalJsonV2 } from "../integrity/index.js";

export type MaybePromise<T> = T | Promise<T>;

export type Subject = { readonly kind: "tenant" } | { readonly kind: "user"; readonly userId: string };

export interface ConnectionKey {
  readonly tenantId: string;
  readonly connectionId: string;
  readonly provider: string;
  readonly subject: Subject;
}

export type ProofResult = "proved" | "mismatch" | "inactive";

/** One sealed token pair. Immutable once stored. Times are epoch milliseconds. */
export interface SealedCredential {
  credentialId: string;
  grantRevision: string;
  accessToken: string;
  refreshToken: string | null;
  expiresAt: number | null;
  savedAt: number;
  /** Scopes the provider reported with this token; null when it reported none. */
  scopes: string[] | null;
}

export interface ConnectionRecord {
  state: "live" | "needs_reconnect";
  /** Why the state is `needs_reconnect`; null while live. */
  reason: string | null;
  accountId: string;
  clientId: string;
  grantRevision: string;
  /** The one credential this connection serves; null after retirement. */
  credentialId: string | null;
  grantedScopes: string[] | null;
  proof: { result: ProofResult; at: number; credentialId: string };
  proofFailedAt: number | null;
  /** Tickets handed to identity checks, in the order they were asked. */
  proofAsked: number;
  /** The highest ticket whose answer was recorded. An answer with a lower ticket is not written. */
  proofAnswered: number;
  stateSince: number;
}

export interface RefreshAttempt {
  generation: number;
  phase: "claimed" | "sent" | "saved";
  sourceCredentialId: string;
  credentialId: string | null;
  expiresAt: number;
}

export interface ConnectAttempt {
  /** The signed deadline of the state that opened it. The nonce is kept until then. */
  exp: number;
  phase: "open" | "closed";
  credentialId: string | null;
}

/** The grant being revoked at the provider after a disconnect. */
export interface Revocation {
  status: "pending" | "done" | "unsupported" | "abandoned";
  /** The proved credential the connection served when it was disconnected; kept only while pending. */
  credential: SealedCredential | null;
  accountId: string;
  clientId: string;
  startedAt: number;
  /** Deadline set at disconnect. A later cleanup can drop the credential after the clock skew allowance. */
  deadlineAt: number;
  attempts: number;
  /** Why it was abandoned: `deadline` or `rejected`. */
  reason: string | null;
}

export interface RunLease {
  runId: string;
  generation: number;
  grantRevision: string;
  startedAt: number;
  expiresAt: number;
  /** The hints, by id and stamp number, that were pending when the run began. A complete run removes exactly these. */
  hints: { id: string; rev: number }[];
}

export interface LastRun {
  at: number;
  ok: boolean;
  fetched: number;
  written: number;
  error: string | null;
  /** Consecutive failed runs. */
  failures: number;
}

export interface Hint {
  hint: string;
  at: number;
  /** The stamp number: unique per connection, so a hint stamped again under one id is a different hint. */
  rev: number;
}

/** Everything stored for one connection. Plain JSON; tokens appear only sealed. */
export interface ConnectionDoc {
  v: 1;
  key: ConnectionKey;
  retiredAt: number | null;
  record: ConnectionRecord | null;
  credentials: Record<string, SealedCredential>;
  /** Connect attempts by state nonce. */
  connects: Record<string, ConnectAttempt>;
  refresh: RefreshAttempt | null;
  /** Refresh submissions of one credential's refresh token that got no response. */
  unanswered: { credentialId: string; count: number; lastAt?: number } | null;
  generation: number;
  revocation: Revocation | null;
  purgedAt: number | null;
  /** After a disconnect, the time until which a sync page already in flight may still be written. */
  quietUntil: number | null;
  run: RunLease | null;
  cursor: string | null;
  lastRun: LastRun | null;
  /** Webhook hints no complete run has consumed, by endpoint, delivery id and event index. */
  hints: Record<string, Hint>;
  /** Deliveries already stamped, with the time until which each is remembered. */
  receipts: Record<string, number>;
  hintSeq: number;
}

export type WriteResult = "written" | "conflict" | "expired" | "account_claimed" | "not_permitted";

export interface ConnectionStore {
  /** Read the current state through the configured storage port. */
  read(key: ConnectionKey): Promise<{ doc: ConnectionDoc; version: string } | null>;
  /**
   * Stores `doc` only if the stored version equals `expectedVersion` (null: nothing stored).
   * With `bind`, the same atomic step applies the application's rule for which tenant and
   * subject may hold `accountId`, and refuses with `account_claimed` or `not_permitted`.
   * With `notAfter`, the store refuses with `expired` if its own clock is past that time when
   * the write commits.
   */
  write(
    key: ConnectionKey,
    doc: ConnectionDoc,
    expectedVersion: string | null,
    options?: { bind?: { accountId: string }; notAfter?: number },
  ): Promise<WriteResult>;
}

export interface SealBinding {
  key: ConnectionKey;
  credentialId: string;
  grantRevision: string;
  field: "access_token" | "refresh_token";
}

export interface Sealer {
  /** Encrypt a value and bind it to the supplied associated data. */
  seal(plaintext: string, binding: SealBinding): Promise<string>;
  /** Authenticate and decrypt a sealed value using the same associated data used to seal it. */
  open(sealed: string, binding: SealBinding): Promise<string>;
}

export interface OAuthClient {
  clientId: string;
  clientSecret: string;
}

export interface TokenResponse {
  accessToken: string;
  /** Omitted: keep the previous refresh token. Null: none was issued. */
  refreshToken?: string | null;
  expiresInSeconds?: number | null;
  grantedScopes?: readonly string[];
}

export interface Identity {
  active: boolean;
  accountId: string | null;
  grantedScopes?: readonly string[];
}

export type ErrorClass = "terminal" | "transient" | "ambiguous";

/** Provider rows are serializable data. The sink receives a by-value snapshot taken at yield. */
export interface Resource {
  externalId: string;
  occurredAt: Date;
}

export interface WebhookRequest {
  method: string;
  /** The external URL the provider called, as the application knows it. */
  url: string;
  headers: Headers;
  raw: Uint8Array;
}

export interface VerifiedDelivery {
  /** Covered by the signature and the same on every provider retry of this delivery. */
  deliveryId: string;
  signedAt: number;
  events: readonly { accountId: string; hint: string }[];
}

export interface SinkContext {
  key: ConnectionKey;
  accountId: string;
  /**
   * `generation` is a fencing token: for one connection it only ever rises, across runs,
   * refreshes, disconnect and purge. A sink keeps the highest it has seen for the key and
   * refuses a write that carries a lower one.
   */
  fence: { runId: string; generation: number; grantRevision: string };
  pageIndex: number;
}

export interface ResourceSink<R extends Resource = Resource> {
  /**
   * Idempotent on `(key, externalId)`. Returns `fenced: true`, having written nothing, when
   * `context.fence.generation` is lower than the highest generation it has seen for the key.
   * Otherwise every resource of the page is counted once: `written` (stored now), `unchanged`
   * (already stored), `rejected` or `deferred`. A page whose counts do not add up to its length
   * is treated as not fully handled.
   */
  write(
    resources: readonly R[],
    context: SinkContext,
  ): Promise<{ written: number; unchanged?: number; rejected?: number; deferred?: number; fenced?: boolean }>;
}

export interface ProviderStrategy {
  provider: string;
  oauth: {
    authorizeUrl: string;
    tokenUrl: string;
    scopes: readonly string[];
    requiredScopes?: readonly string[];
    /** What a second submission of one refresh token does at this provider. */
    /**
     * `rotating`: each refresh returns a new refresh token and the old one may stop working.
     * After a submission that got no usable answer the next one waits `backoffMs`, doubling up
     * to 15 minutes (default 30 seconds when `maxUnanswered` is not set, else none).
     * `maxUnanswered` is for a provider that penalises reuse of a refresh token: at that many
     * unanswered submissions the module stops sending and the connection needs a reconnect.
     */
    refreshTokens: "stable" | "none" | { rotating: { maxUnanswered?: number; backoffMs?: number } };
    /**
     * The provider guarantees that a refresh token it returns belongs to the same grant as the
     * access token returned with it. Only then is the refresh token kept and passed to `revoke`.
     */
    refreshTokenSameGrant?: boolean;
    extraAuthorizeParams?: Readonly<Record<string, string>>;
  };
  /** Which account this exact token belongs to. Throw when the provider cannot say. */
  identify(ctx: { accessToken: string; client: OAuthClient; fetch: typeof fetch; signal: AbortSignal }): Promise<Identity>;
  /** Exchange a short-lived authorization code for provider tokens. */
  exchangeCode?(ctx: {
    code: string;
    codeVerifier: string;
    redirectUri: string;
    client: OAuthClient;
    fetch: typeof fetch;
    signal: AbortSignal;
  }): Promise<TokenResponse>;
  /** Request replacement tokens for the current grant. */
  refresh?(ctx: { refreshToken: string; client: OAuthClient; fetch: typeof fetch; signal: AbortSignal }): Promise<TokenResponse>;
  /**
   * Revokes the grant at the provider. Must be safe to call twice. `refreshToken` is null unless
   * `oauth.refreshTokenSameGrant` is true: only the access token is proved to be the account's.
   */
  revoke?(ctx: { accessToken: string; refreshToken: string | null; accountId: string; client: OAuthClient; fetch: typeof fetch; signal: AbortSignal }): Promise<void>;
  /** Everything after `cursor`, one page at a time. */
  fetchResources?(ctx: {
    key: ConnectionKey;
    accountId: string;
    accessToken: string;
    cursor: string | null;
    fetch: typeof fetch;
    signal: AbortSignal;
  }): AsyncIterable<{ resources: readonly Resource[]; cursor?: string }>;
  webhook?: {
    /** How far `signedAt` may be from now. */
    toleranceMs: number;
    /** How long the provider keeps retrying one delivery. */
    retryHorizonMs: number;
    /** Null unless the signature over method, URL and raw body verifies. */
    verify(request: WebhookRequest, secret: string): VerifiedDelivery | null;
  };
  /**
   * `terminal`: the provider rejected the grant. `transient`: the provider answered with an
   * error and did not use the token. `ambiguous`: no answer arrived.
   */
  classifyError?(error: unknown): ErrorClass;
}

export interface Hosts {
  /** The OAuth client for this connection. `clientId` is null when a first connect chooses one. */
  client(key: ConnectionKey, clientId: string | null, purpose: string): MaybePromise<OAuthClient>;
  /** The application's registration of a webhook endpoint. Needed for `intake`. */
  endpoint?(endpointId: string): MaybePromise<{ provider: string; clientId: string; secret: string } | null>;
  /** The connections that may receive events for this account from this endpoint. Needed for `intake`. */
  route?(input: { endpointId: string; provider: string; clientId: string; accountId: string }): MaybePromise<readonly ConnectionKey[]>;
}

export interface ConnectionsOptions {
  store: ConnectionStore;
  strategies: readonly ProviderStrategy[];
  hosts: Hosts;
  /** HMAC key for OAuth state, at least 32 bytes. */
  stateKey: () => MaybePromise<Uint8Array>;
  /** Absent in a process that may not open tokens: connect and `accessToken` then throw. */
  sealer?: Sealer;
  now?: () => number;
  sleep?: (ms: number) => Promise<void>;
  fetch?: typeof fetch;
  stateLifetimeMs?: number;
  refreshLeaseMs?: number;
  /** How often a caller that found a refresh in progress looks again. */
  refreshPollMs?: number;
  expirySkewMs?: number;
  unknownExpiryRefreshMs?: number;
  runLeaseMs?: number;
  revocationDeadlineMs?: number;
  /** How many times `disconnect` tries the provider before returning. Default 3. */
  revocationAttempts?: number;
  revocationBackoffMs?: number;
  /** Runs `task` later without keeping the process alive. Used to retry a pending revocation. Default: an unref'd timer. */
  schedule?: (task: () => void, delayMs: number) => void;
  /** How many times a refreshed token is sealed and saved again after a sealer or store error. Default 3. */
  saveAttempts?: number;
  /** How far apart the clocks of the application's instances may be. Default 60 seconds. */
  clockSkewMs?: number;
  /** Allows `http:` token and authorize URLs on hosts other than localhost. For tests. */
  allowInsecureUrls?: boolean;
}

export type ConnectionErrorCode =
  | "tenant_boundary"
  | "not_connected"
  | "revoked"
  | "needs_reconnect"
  | "grant_changed"
  | "provider_unavailable"
  | "no_sealer"
  | "unknown_provider"
  | "invalid_strategy"
  | "not_configured"
  | "invalid_argument"
  | "seal_failed"
  | "run_displaced"
  | "contention";

/** Carries a code and ids only. Never a token, and never a provider error as `cause`. */
export class ConnectionError extends Error {
  constructor(readonly code: ConnectionErrorCode, detail?: string) {
    super(detail ? `${code}: ${detail}` : code);
    this.name = "ConnectionError";
  }
}

const OAUTH_ERROR_CODES = new Set([
  "invalid_request",
  "invalid_client",
  "invalid_grant",
  "unauthorized_client",
  "unsupported_grant_type",
  "invalid_scope",
  "access_denied",
  "server_error",
  "temporarily_unavailable",
  "invalid_token",
  "slow_down",
]);

/** A token endpoint answered with an error. `oauthError` is one of the known OAuth error codes or null, never provider text. */
export class OAuthTokenError extends Error {
  readonly oauthError: string | null;
  constructor(readonly status: number, oauthError: string | null) {
    const code = oauthError !== null && OAUTH_ERROR_CODES.has(oauthError) ? oauthError : null;
    super(`token endpoint returned ${status}${code ? ` ${code}` : ""}`);
    this.name = "OAuthTokenError";
    this.oauthError = code;
  }
}

/** A token endpoint answered with success and a body that cannot be used. The grant may have been consumed. */
export class OAuthResponseError extends Error {
  constructor() {
    super("token endpoint returned an unusable success response");
    this.name = "OAuthResponseError";
  }
}

export interface ConnectionView {
  key: ConnectionKey;
  state: "live" | "needs_reconnect" | "revoked";
  reason: string | null;
  accountId: string | null;
  clientId: string | null;
  grantRevision: string | null;
  grantedScopes: string[] | null;
  accessExpiresAt: number | null;
  proof: { result: ProofResult; at: number; current: boolean } | null;
  proofFailedAt: number | null;
  stateSince: number | null;
  purged: boolean;
  revocation: Revocation["status"] | null;
  lastRun: LastRun | null;
  cursor: string | null;
  pendingHints: number;
}

export interface Health {
  status: "purged" | "disconnected" | "needs_reconnect" | "limited" | "delayed" | "unverified" | "healthy";
  action: "none" | "reconnect" | "wait";
  reason: string | null;
  since: number | null;
  lastProofAt: number | null;
  lastRunAt: number | null;
  /** `revocation_pending` until the provider confirms, the deadline passes, or the strategy cannot revoke. */
  providerGrant: "active" | "revoked" | "not_revoked" | "revocation_pending" | "unknown";
}

export type RunResult =
  /** `complete` is false when a page was not fully handled: the cursor and the hints are then left as they were. `cursor` is the stored one. */
  | { status: "completed"; complete: boolean; fetched: number; written: number; unchanged: number; rejected: number; deferred: number; cursor: string | null }
  | { status: "busy" | "not_admitted" | "displaced" }
  | { status: "failed"; error: string };

export type IntakeResult =
  | { status: "accepted"; stamped: number; duplicates: number }
  | { status: "rejected"; reason: "unknown_endpoint" | "no_webhook" | "bad_signature" | "stale" | "malformed" };

export type DisconnectResult = { status: "retired" | "already_retired"; revocation: Revocation["status"] | null };

export type PurgeResult =
  | { status: "purged" | "already_purged" }
  | { status: "refused"; reason: "not_found" | "not_disconnected" | "revocation_pending" | "run_in_flight" };

export type ConnectRejection =
  | "bad_state"
  | "expired"
  | "bad_nonce"
  | "session_mismatch"
  | "not_authorized"
  | "replayed"
  | "too_late"
  | "retired"
  | "target_changed"
  | "retry_connect"
  | "account_changed"
  | "account_claimed"
  | "not_permitted";

export type CompleteConnectResult =
  | { status: "connected"; key: ConnectionKey; accountId: string; grantRevision: string }
  | { status: "rejected"; reason: ConnectRejection };

export interface VerifiedState {
  key: ConnectionKey;
  actorId: string;
  purpose: string;
  reconnect: boolean;
}

export interface CookieAttributes {
  httpOnly: true;
  secure: true;
  sameSite: "lax";
  path: string;
  maxAgeSeconds: number;
}

export interface AccessToken {
  accessToken: string;
  expiresAt: number | null;
  credentialId: string;
}

interface StatePayload {
  v: 2;
  key: ConnectionKey;
  actor: string;
  purpose: string;
  target: { grantRevision: string; accountId: string } | null;
  clientId: string;
  scopes: string[];
  redirectUri: string;
  nonce: string;
  iat: number;
  exp: number;
}

const RESERVED_AUTHORIZE_PARAMS = new Set([
  "client_id",
  "redirect_uri",
  "state",
  "scope",
  "response_type",
  "code_challenge",
  "code_challenge_method",
]);

const FUTURE_SKEW_MS = 60_000;
const MAX_WRITE_ATTEMPTS = 50;
const MAX_TOKEN_ROUNDS = 1000;
const MAX_PENDING_HINTS = 100;
const MAX_HINT_LENGTH = 256;
const MAX_DELIVERY_EVENTS = 1000;

const text = (value: unknown, name: string): string => {
  if (typeof value !== "string" || value === "") throw new ConnectionError("invalid_argument", name);
  return value;
};

/** A frozen key holding exactly the four parts, so no caller can change it or add to it afterwards. */
function canonicalKey(input: ConnectionKey): ConnectionKey {
  const given = input?.subject;
  const subject: Subject =
    given?.kind === "user" ? { kind: "user", userId: text(given.userId, "subject.userId") } : given?.kind === "tenant" ? { kind: "tenant" } : (text(undefined, "subject") as never);
  return Object.freeze({
    tenantId: text(input.tenantId, "tenantId"),
    connectionId: text(input.connectionId, "connectionId"),
    provider: text(input.provider, "provider"),
    subject: Object.freeze(subject),
  });
}

const copyKey = (key: ConnectionKey): ConnectionKey => ({ tenantId: key.tenantId, connectionId: key.connectionId, provider: key.provider, subject: { ...key.subject } });

function keyText(key: ConnectionKey): string {
  return Buffer.from(canonicalJsonV2(copyKey(canonicalKey(key)) as unknown as Record<string, unknown>)).toString("utf8");
}

/** Compare the identity fields of two connection keys. */
export function sameKey(a: ConnectionKey, b: ConnectionKey): boolean {
  return keyText(a) === keyText(b);
}

function normalizeScopes(scopes: readonly string[] | undefined): string[] | null {
  if (scopes === undefined) return null;
  return [...new Set(scopes.filter(Boolean))].sort();
}

function emptyDoc(key: ConnectionKey): ConnectionDoc {
  return {
    v: 1, key: copyKey(key), retiredAt: null, record: null, credentials: {}, connects: {}, refresh: null, unanswered: null, generation: 0,
    revocation: null, purgedAt: null, quietUntil: null, run: null, cursor: null, lastRun: null, hints: {}, receipts: {}, hintSeq: 0,
  };
}

/** Drops connect attempts past their signed deadline, with any credential only they hold. */
function pruneConnects(doc: ConnectionDoc, now: number, clockSkewMs: number): void {
  for (const [nonce, attempt] of Object.entries(doc.connects)) {
    // An instance whose clock runs behind may still accept this state, so the nonce outlives it by the skew.
    if (attempt.exp + clockSkewMs >= now) continue;
    if (attempt.credentialId && attempt.credentialId !== doc.record?.credentialId) delete doc.credentials[attempt.credentialId];
    delete doc.connects[nonce];
  }
}

function closeConnect(doc: ConnectionDoc, nonce: string): void {
  const attempt = doc.connects[nonce];
  if (!attempt) return;
  if (attempt.credentialId && attempt.credentialId !== doc.record?.credentialId) delete doc.credentials[attempt.credentialId];
  doc.connects[nonce] = { exp: attempt.exp, phase: "closed", credentialId: null };
}

function needsReconnect(doc: ConnectionDoc, reason: string, now: number): void {
  if (!doc.record || doc.record.state !== "live") return;
  doc.record.state = "needs_reconnect";
  doc.record.reason = reason;
  doc.record.stateSince = now;
}

function view(key: ConnectionKey, doc: ConnectionDoc): ConnectionView {
  const record = doc.record;
  const credential = record?.credentialId ? doc.credentials[record.credentialId] : undefined;
  return {
    key: copyKey(key),
    state: doc.retiredAt !== null ? "revoked" : record?.state ?? "needs_reconnect",
    reason: doc.retiredAt !== null ? "disconnected" : record?.reason ?? null,
    accountId: record?.accountId ?? null,
    clientId: record?.clientId ?? null,
    grantRevision: record?.grantRevision ?? null,
    grantedScopes: record?.grantedScopes ?? null,
    accessExpiresAt: credential?.expiresAt ?? null,
    proof: record ? { result: record.proof.result, at: record.proof.at, current: record.proof.credentialId === record.credentialId } : null,
    proofFailedAt: record?.proofFailedAt ?? null,
    stateSince: doc.purgedAt ?? doc.retiredAt ?? record?.stateSince ?? null,
    purged: doc.purgedAt !== null,
    revocation: doc.revocation?.status ?? null,
    lastRun: doc.lastRun,
    cursor: doc.cursor,
    pendingHints: Object.keys(doc.hints).length,
  };
}

/** A pure summary for a screen. Codes only. */
export function connectionHealth(
  connection: ConnectionView,
  now: number,
  options: { proofMaxAgeMs?: number; requiredScopes?: readonly string[] } = {},
): Health {
  const base = { reason: connection.reason, since: connection.stateSince, lastProofAt: connection.proof?.at ?? null, lastRunAt: connection.lastRun?.at ?? null };
  if (connection.state === "revoked") {
    const providerGrant = connection.revocation === "done" ? "revoked" : connection.revocation === "pending" ? "revocation_pending" : "not_revoked";
    return { ...base, status: connection.purged ? "purged" : "disconnected", action: "none", providerGrant };
  }
  if (connection.state === "needs_reconnect" || connection.proof?.result === "mismatch") {
    return { ...base, status: "needs_reconnect", action: "reconnect", providerGrant: "unknown" };
  }
  const granted = connection.grantedScopes;
  const missing = granted === null ? [] : (options.requiredScopes ?? []).filter((scope) => !granted.includes(scope));
  if (missing.length > 0) {
    return { ...base, status: "limited", action: "reconnect", reason: "scope_missing", providerGrant: "active" };
  }
  if (connection.lastRun && !connection.lastRun.ok) {
    return { ...base, status: "delayed", action: "wait", reason: connection.lastRun.error, providerGrant: "unknown" };
  }
  const proof = connection.proof;
  const stale =
    !proof ||
    proof.result !== "proved" ||
    !proof.current ||
    (options.proofMaxAgeMs !== undefined && now - proof.at > options.proofMaxAgeMs) ||
    (connection.proofFailedAt !== null && connection.proofFailedAt > proof.at);
  if (stale) return { ...base, status: "unverified", action: "wait", providerGrant: "unknown" };
  return { ...base, status: "healthy", action: "none", providerGrant: "active" };
}

/**
 * AES-256-GCM sealer. The binding is the additional data, so a ciphertext does not open under
 * another tenant, connection, credential, grant or field. With `dataKeys`, each value gets its
 * own data key, stored wrapped beside the ciphertext.
 */
export function aesGcmSealer(
  options:
    | { keyProvider: () => MaybePromise<Uint8Array> }
    | { dataKeys: { generate(): MaybePromise<{ key: Uint8Array; wrapped: string }>; unwrap(wrapped: string): MaybePromise<Uint8Array> } },
): Sealer {
  const aad = (binding: SealBinding) =>
    canonicalJsonV2({
      key: JSON.parse(keyText(binding.key)) as Record<string, unknown>,
      credentialId: binding.credentialId,
      grantRevision: binding.grantRevision,
      field: binding.field,
    });
  if ("keyProvider" in options) {
    const envelope = createAesGcmEnvelope({ keyProvider: options.keyProvider });
    return {
      seal: (plaintext, binding) => envelope.seal(plaintext, aad(binding)),
      open: (sealed, binding) => envelope.open(sealed, aad(binding)),
    };
  }
  const { dataKeys } = options;
  return {
    async seal(plaintext, binding) {
      const { key, wrapped } = await dataKeys.generate();
      const sealed = await createAesGcmEnvelope({ keyProvider: () => key }).seal(plaintext, aad(binding));
      return `dk1.${Buffer.from(wrapped, "utf8").toString("base64url")}.${sealed}`;
    },
    async open(sealed, binding) {
      const [tag, wrapped, ...rest] = sealed.split(".");
      if (tag !== "dk1" || !wrapped || rest.length === 0) throw new Error("malformed sealed value");
      const key = await dataKeys.unwrap(Buffer.from(wrapped, "base64url").toString("utf8"));
      return createAesGcmEnvelope({ keyProvider: () => key }).open(rest.join("."), aad(binding));
    },
  };
}

async function tokenRequest(
  fetchImpl: typeof fetch,
  tokenUrl: string,
  params: Record<string, string>,
  signal: AbortSignal,
): Promise<TokenResponse> {
  const response = await fetchImpl(tokenUrl, {
    method: "POST",
    headers: { "content-type": "application/x-www-form-urlencoded", accept: "application/json" },
    body: new URLSearchParams(params).toString(),
    // A redirect would resend the client secret and the code or refresh token to another address.
    redirect: "error",
    signal,
  });
  let body: Record<string, unknown> | null = null;
  try {
    const parsed: unknown = await response.json();
    if (parsed && typeof parsed === "object") body = parsed as Record<string, unknown>;
  } catch {
    // A body that is not JSON carries no OAuth error code.
  }
  if (!response.ok) throw new OAuthTokenError(response.status, typeof body?.error === "string" ? body.error : null);
  if (!body || typeof body.access_token !== "string" || body.access_token === "") throw new OAuthResponseError();
  return {
    accessToken: body.access_token,
    ...(typeof body.refresh_token === "string" ? { refreshToken: body.refresh_token } : body.refresh_token === null ? { refreshToken: null } : {}),
    ...(typeof body.expires_in === "number" ? { expiresInSeconds: body.expires_in } : {}),
    ...(typeof body.scope === "string" ? { grantedScopes: body.scope.split(" ").filter(Boolean) } : {}),
  };
}

/** Copies a strategy's answer once, so what is sealed and what is proved are the same token. */
function snapshotTokens(tokens: TokenResponse): TokenResponse {
  if (!tokens || typeof tokens.accessToken !== "string" || tokens.accessToken === "") throw new OAuthResponseError();
  const refreshToken = tokens.refreshToken;
  if (refreshToken !== undefined && refreshToken !== null && (typeof refreshToken !== "string" || refreshToken === "")) throw new OAuthResponseError();
  const expires = tokens.expiresInSeconds;
  return {
    accessToken: tokens.accessToken,
    ...(refreshToken !== undefined ? { refreshToken } : {}),
    ...(typeof expires === "number" && Number.isFinite(expires) && expires >= 0 ? { expiresInSeconds: expires } : {}),
    ...(Array.isArray(tokens.grantedScopes) ? { grantedScopes: tokens.grantedScopes.filter((scope): scope is string => typeof scope === "string") } : {}),
  };
}

/**
 * A 400 or 401 that names `invalid_grant` is terminal. Any other 4xx is transient: the request
 * was refused before the grant was used. Everything else is ambiguous, including a 5xx, which
 * a gateway can return after the provider has already used the grant.
 */
function defaultClassify(error: unknown): ErrorClass {
  if (error instanceof OAuthTokenError) {
    if ((error.status === 400 || error.status === 401) && error.oauthError === "invalid_grant") return "terminal";
    return error.status >= 400 && error.status < 500 ? "transient" : "ambiguous";
  }
  return "ambiguous";
}

export interface ConnectionHandle {
  readonly key: ConnectionKey;
  /** Read the stored connection identified by the supplied key. */
  load(): Promise<ConnectionView | null>;
  /** Check availability before relying on this connection. */
  health(options?: { proofMaxAgeMs?: number }): Promise<Health | null>;
  /** Start authorization and retain the returned state for the callback. */
  beginConnect(input: { actorId: string; redirectUri: string; purpose?: string }): Promise<{
    authorizeUrl: string;
    cookie: { value: string; attributes: CookieAttributes };
  }>;
  /** A usable access token for the grant and account the caller was admitted for. */
  accessToken(expect: { grantRevision: string; accountId: string }): Promise<AccessToken>;
  /** Asks the provider which account the current token belongs to and records the answer. */
  verify(): Promise<"proved" | "inactive" | "mismatch" | "unavailable" | "stale">;
  /**
   * Bars further use and deletes every stored credential but the one needed to revoke the grant
   * at the provider, then retries inline and on a process-local timer if this process has a sealer. Idempotent.
   */
  disconnect(): Promise<DisconnectResult>;
  /** Tries the pending provider revocation again. The application calls this on a schedule until it is not `pending`. */
  revoke(): Promise<Revocation["status"] | "none">;
  /**
   * After a disconnect whose revocation has ended: deletes the application's resources, then
   * leaves a tombstone. `fence.generation` is higher than any run's; a sink records it so that
   * a write still in flight is refused afterwards.
   */
  purge(input: { purgeResources: (key: ConnectionKey, fence: { generation: number }) => Promise<void> }): Promise<PurgeResult>;
  /** One sync run: a lease, a token, pages to the sink, then the cursor. */
  runSync(input: {
    sink: ResourceSink;
    /** The application's own hold. When given, only exactly `true` lets the run start. */
    admit?: (key: ConnectionKey) => MaybePromise<boolean>;
    /** `attempts` 1 to 100 (default 3); `deadlineMs` (default 10 minutes) is checked at every page and before completion. */
    budget?: { attempts?: number; deadlineMs?: number; backoffMs?: number };
  }): Promise<RunResult>;
  /** Webhook hints no run has consumed yet. */
  hints(): Promise<{ id: string; hint: string; at: number }[]>;
}

export interface Connections {
  /** `subject` is `{ kind: "tenant" }` for a connection the whole tenant shares, or one user of it. */
  forTenant(tenantId: string, subject: Subject): { connection(provider: string, connectionId: string): ConnectionHandle };
  /** Process the authorization callback and persist the connected account. */
  completeConnect(input: {
    state: string;
    cookieValue: string | undefined;
    code: string;
    /** Read by the application from its own session. */
    session: { tenantId: string; subject: Subject; actorId: string };
    /** The application rechecks the actor's permission now. Only exactly `true` allows the connect. */
    authorize: (verified: VerifiedState) => MaybePromise<boolean>;
  }): Promise<CompleteConnectResult>;
  /**
   * Takes one webhook delivery for a registered endpoint and stamps a hint on each connection the
   * application routes it to. The only operation that is not scoped to one tenant; it returns counts.
   */
  intake(input: { endpointId: string; request: WebhookRequest }): Promise<IntakeResult>;
}

class BudgetSpent extends Error {}

type Mutation<T> = { result: T; write?: ConnectionDoc; bind?: { accountId: string }; notAfter?: number };

/** Bind connection operations to the supplied provider and persistence ports. */
export function createConnections(options: ConnectionsOptions): Connections {
  const now = options.now ?? (() => Date.now());
  const sleep = options.sleep ?? ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)));
  const fetchImpl = options.fetch ?? fetch;
  const lifetimeMs = options.stateLifetimeMs ?? 10 * 60_000;
  const leaseMs = options.refreshLeaseMs ?? 60_000;
  const pollMs = options.refreshPollMs ?? 250;
  const skewMs = options.expirySkewMs ?? 5 * 60_000;
  const unknownExpiryMs = options.unknownExpiryRefreshMs ?? 30 * 60_000;
  const runLeaseMs = options.runLeaseMs ?? 5 * 60_000;
  const revocationDeadlineMs = options.revocationDeadlineMs ?? 24 * 60 * 60_000;
  const clockSkewMs = options.clockSkewMs ?? FUTURE_SKEW_MS;
  const revocationAttempts = options.revocationAttempts ?? 3;
  const revocationBackoffMs = options.revocationBackoffMs ?? 1000;
  const saveAttempts = options.saveAttempts ?? 3;
  const schedule =
    options.schedule ??
    ((task: () => void, delayMs: number) => {
      setTimeout(task, delayMs).unref();
    });
  for (const [name, value] of Object.entries({ revocationAttempts, saveAttempts })) {
    if (!Number.isInteger(value) || value < 1) throw new ConnectionError("invalid_argument", name);
  }
  for (const [name, value] of Object.entries({ lifetimeMs, leaseMs, pollMs, skewMs, unknownExpiryMs, runLeaseMs, revocationDeadlineMs, clockSkewMs, revocationBackoffMs })) {
    if (!Number.isFinite(value) || value < 0) throw new ConnectionError("invalid_argument", name);
  }
  const secureUrl = (value: string): boolean => {
    const url = new URL(value);
    if (url.protocol === "https:") return true;
    return url.protocol === "http:" && (options.allowInsecureUrls === true || ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname));
  };

  const duration = (value: unknown, name: string): number => {
    if (typeof value !== "number" || !Number.isFinite(value) || value < 0) throw new ConnectionError("invalid_strategy", name);
    return value;
  };
  const strategies = new Map<string, ProviderStrategy>();
  for (const given of options.strategies) {
    // The configuration is copied and frozen here, so what was validated is what is used.
    const rotating = typeof given.oauth.refreshTokens === "object" ? { rotating: Object.freeze({ ...(given.oauth.refreshTokens.rotating.maxUnanswered !== undefined ? { maxUnanswered: given.oauth.refreshTokens.rotating.maxUnanswered } : {}), ...(given.oauth.refreshTokens.rotating.backoffMs !== undefined ? { backoffMs: given.oauth.refreshTokens.rotating.backoffMs } : {}) }) } : given.oauth.refreshTokens;
    const webhook = given.webhook;
    // Methods are captured now too: replacing one on the caller's object later changes nothing.
    const fns = {
      identify: given.identify,
      exchangeCode: given.exchangeCode,
      refresh: given.refresh,
      revoke: given.revoke,
      fetchResources: given.fetchResources,
      classifyError: given.classifyError,
      verify: webhook?.verify,
    };
    const strategy: ProviderStrategy = Object.freeze({
      provider: text(given.provider, "provider"),
      oauth: Object.freeze({
        authorizeUrl: given.oauth.authorizeUrl,
        tokenUrl: given.oauth.tokenUrl,
        scopes: Object.freeze([...given.oauth.scopes]),
        ...(given.oauth.requiredScopes ? { requiredScopes: Object.freeze([...given.oauth.requiredScopes]) } : {}),
        refreshTokens: Object.freeze(rotating),
        ...(given.oauth.refreshTokenSameGrant === true ? { refreshTokenSameGrant: true } : {}),
        ...(given.oauth.extraAuthorizeParams ? { extraAuthorizeParams: Object.freeze({ ...given.oauth.extraAuthorizeParams }) } : {}),
      }),
      identify: (ctx: Parameters<ProviderStrategy["identify"]>[0]) => fns.identify.call(given, ctx),
      ...(given.exchangeCode ? { exchangeCode: (ctx: Parameters<NonNullable<ProviderStrategy["exchangeCode"]>>[0]) => fns.exchangeCode!.call(given, ctx) } : {}),
      ...(given.refresh ? { refresh: (ctx: Parameters<NonNullable<ProviderStrategy["refresh"]>>[0]) => fns.refresh!.call(given, ctx) } : {}),
      ...(given.revoke ? { revoke: (ctx: Parameters<NonNullable<ProviderStrategy["revoke"]>>[0]) => fns.revoke!.call(given, ctx) } : {}),
      ...(given.fetchResources ? { fetchResources: (ctx: Parameters<NonNullable<ProviderStrategy["fetchResources"]>>[0]) => fns.fetchResources!.call(given, ctx) } : {}),
      ...(webhook
        ? {
            webhook: Object.freeze({
              toleranceMs: duration(webhook.toleranceMs, `${given.provider} webhook.toleranceMs`),
              retryHorizonMs: duration(webhook.retryHorizonMs, `${given.provider} webhook.retryHorizonMs`),
              verify: (request: WebhookRequest, secret: string) => fns.verify!.call(webhook, request, secret),
            }),
          }
        : {}),
      ...(given.classifyError ? { classifyError: (error: unknown) => fns.classifyError!.call(given, error) } : {}),
    });
    for (const name of Object.keys(strategy.oauth.extraAuthorizeParams ?? {})) {
      if (RESERVED_AUTHORIZE_PARAMS.has(name)) throw new ConnectionError("invalid_strategy", `${strategy.provider} sets reserved parameter ${name}`);
    }
    if (!secureUrl(strategy.oauth.authorizeUrl) || !secureUrl(strategy.oauth.tokenUrl)) throw new ConnectionError("invalid_strategy", `${strategy.provider} has a URL that is not https`);
    const kind = strategy.oauth.refreshTokens;
    if (typeof kind === "object") {
      const { maxUnanswered: limit, backoffMs: wait } = kind.rotating;
      if (limit !== undefined && !(Number.isInteger(limit) && limit >= 1)) throw new ConnectionError("invalid_strategy", `${strategy.provider} maxUnanswered must be a whole number of at least 1`);
      if (wait !== undefined) duration(wait, `${strategy.provider} backoffMs`);
    }
    strategies.set(strategy.provider, strategy);
  }
  const strategyFor = (provider: string): ProviderStrategy => {
    const strategy = strategies.get(provider);
    if (!strategy) throw new ConnectionError("unknown_provider", provider);
    return strategy;
  };
  const sealer = (): Sealer => {
    if (!options.sealer) throw new ConnectionError("no_sealer");
    return options.sealer;
  };
  // A sealer's own error may quote what it was given, so it never leaves this module.
  const seal = async (plaintext: string, bound: SealBinding): Promise<string> => {
    const impl = sealer();
    try {
      return await impl.seal(plaintext, bound);
    } catch {
      throw new ConnectionError("seal_failed", bound.key.connectionId);
    }
  };
  const open = async (sealed: string, bound: SealBinding): Promise<string> => {
    const impl = sealer();
    try {
      return await impl.open(sealed, bound);
    } catch {
      throw new ConnectionError("seal_failed", bound.key.connectionId);
    }
  };
  /** The client the application returns must be the one the grant was issued to. */
  const clientFor = async (key: ConnectionKey, clientId: string | null, purpose: string): Promise<OAuthClient> => {
    const client = await options.hosts.client(copyKey(key), clientId, purpose);
    if (typeof client?.clientId !== "string" || client.clientId === "" || typeof client.clientSecret !== "string") throw new ConnectionError("not_configured", "client");
    if (clientId !== null && client.clientId !== clientId) throw new ConnectionError("not_configured", "client changed");
    return { clientId: client.clientId, clientSecret: client.clientSecret };
  };

  async function read(key: ConnectionKey): Promise<{ doc: ConnectionDoc; version: string } | null> {
    const stored = await options.store.read(key);
    if (stored && !sameKey(stored.doc.key, key)) throw new ConnectionError("tenant_boundary", key.connectionId);
    return stored;
  }

  /** Read, decide, conditionally write; repeated until the write is not a conflict. */
  async function mutate<T>(key: ConnectionKey, decide: (doc: ConnectionDoc | null, at: number) => Mutation<T>): Promise<T | WriteRefusal> {
    const writeOptions = (decision: Mutation<T>) =>
      decision.bind || decision.notAfter !== undefined
        ? { ...(decision.bind ? { bind: decision.bind } : {}), ...(decision.notAfter !== undefined ? { notAfter: decision.notAfter } : {}) }
        : undefined;
    for (let attempt = 0; attempt < MAX_WRITE_ATTEMPTS; attempt += 1) {
      const stored = await read(key);
      const decision = decide(stored ? structuredClone(stored.doc) : null, now());
      if (!decision.write) return decision.result;
      const outcome = await options.store.write(key, decision.write, stored?.version ?? null, writeOptions(decision));
      if (outcome === "written") return decision.result;
      if (outcome !== "conflict") return new WriteRefusal(outcome, decision.notAfter);
    }
    throw new ConnectionError("contention", key.connectionId);
  }

  class WriteRefusal {
    constructor(readonly reason: "account_claimed" | "not_permitted" | "expired", readonly notAfter?: number) {}
  }

  const binding = (key: ConnectionKey, credential: Pick<SealedCredential, "credentialId" | "grantRevision">, field: SealBinding["field"]): SealBinding => ({
    key,
    credentialId: credential.credentialId,
    grantRevision: credential.grantRevision,
    field,
  });

  async function sealTokens(
    key: ConnectionKey,
    ids: { credentialId: string; grantRevision: string },
    tokens: TokenResponse,
    previousRefresh: string | null,
    /** When the provider's answer arrived. The expiry is counted from then, however often sealing is retried. */
    at: number,
  ): Promise<SealedCredential> {
    const refresh = tokens.refreshToken === undefined ? previousRefresh : tokens.refreshToken;
    return {
      ...ids,
      accessToken: await seal(tokens.accessToken, binding(key, ids, "access_token")),
      refreshToken: refresh === null ? null : await seal(refresh, binding(key, ids, "refresh_token")),
      expiresAt: tokens.expiresInSeconds == null ? null : at + tokens.expiresInSeconds * 1000,
      savedAt: at,
      scopes: normalizeScopes(tokens.grantedScopes),
    };
  }

  /** Never throws: any failure to get a definite answer is `unavailable`. */
  async function identify(strategy: ProviderStrategy, client: OAuthClient, accessToken: string): Promise<Identity | "unavailable"> {
    try {
      const identity = await strategy.identify({ accessToken, client, fetch: fetchImpl, signal: AbortSignal.timeout(leaseMs) });
      if (identity.active && !identity.accountId) return "unavailable";
      return identity;
    } catch {
      return "unavailable";
    }
  }

  async function stateMac(payload: string): Promise<Buffer> {
    const key = Buffer.from(await options.stateKey());
    if (key.length < 32) throw new Error("state key must be at least 32 bytes");
    return createHmac("sha256", key).update(payload).digest();
  }

  async function beginConnect(
    key: ConnectionKey,
    input: { actorId: string; redirectUri: string; purpose?: string },
  ): Promise<{ authorizeUrl: string; cookie: { value: string; attributes: CookieAttributes } }> {
    const strategy = strategyFor(key.provider);
    // Read once, before any await: the signed scopes and the requested scopes are the same list.
    const scopes = [...strategy.oauth.scopes];
    const extraParams = Object.entries(strategy.oauth.extraAuthorizeParams ?? {});
    const authorizeUrl = strategy.oauth.authorizeUrl;
    const redirectUri = text(input.redirectUri, "redirectUri");
    const actor = text(input.actorId, "actorId");
    const purpose = input.purpose ?? "connect";
    const stored = await read(key);
    if (stored?.doc.retiredAt != null) throw new ConnectionError("revoked", key.connectionId);
    const record = stored?.doc.record ?? null;
    const client = await clientFor(key, record?.clientId ?? null, purpose);
    const nonce = randomBytes(32).toString("base64url");
    const verifier = randomBytes(32).toString("base64url");
    const iat = now();
    const payload: StatePayload = {
      v: 2,
      key: copyKey(key),
      actor,
      purpose,
      target: record ? { grantRevision: record.grantRevision, accountId: record.accountId } : null,
      clientId: client.clientId,
      scopes,
      redirectUri,
      nonce,
      iat,
      exp: iat + lifetimeMs,
    };
    const encoded = Buffer.from(canonicalJsonV2(payload)).toString("base64url");
    const state = `${encoded}.${(await stateMac(encoded)).toString("base64url")}`;
    const url = new URL(authorizeUrl);
    for (const [name, value] of extraParams) url.searchParams.set(name, value);
    url.searchParams.set("response_type", "code");
    url.searchParams.set("client_id", client.clientId);
    url.searchParams.set("redirect_uri", redirectUri);
    url.searchParams.set("scope", scopes.join(" "));
    url.searchParams.set("state", state);
    url.searchParams.set("code_challenge", createHash("sha256").update(verifier).digest("base64url"));
    url.searchParams.set("code_challenge_method", "S256");
    return {
      authorizeUrl: url.toString(),
      cookie: {
        value: `${nonce}.${verifier}`,
        attributes: {
          httpOnly: true,
          secure: true,
          sameSite: "lax",
          path: new URL(redirectUri).pathname,
          maxAgeSeconds: Math.ceil(lifetimeMs / 1000),
        },
      },
    };
  }

  async function readState(state: string): Promise<StatePayload | null> {
    const [encoded, mac, extra] = state.split(".");
    if (!encoded || !mac || extra !== undefined) return null;
    const expected = await stateMac(encoded);
    const given = Buffer.from(mac, "base64url");
    if (given.length !== expected.length || !timingSafeEqual(given, expected)) return null;
    try {
      const payload = JSON.parse(Buffer.from(encoded, "base64url").toString("utf8")) as StatePayload;
      return payload.v === 2 ? payload : null;
    } catch {
      return null;
    }
  }

  function clearRunForGrantChange(doc: ConnectionDoc, at: number): void {
    const until = Math.max(doc.quietUntil ?? 0, doc.run ? doc.run.expiresAt + clockSkewMs : 0);
    doc.quietUntil = until > at ? until : null;
    doc.run = null;
  }

  async function completeConnect(input: Parameters<Connections["completeConnect"]>[0]): Promise<CompleteConnectResult> {
    const reject = (reason: ConnectRejection): CompleteConnectResult => ({ status: "rejected", reason });
    // Before anything is consumed: a process that cannot seal must not take the code or the nonce.
    sealer();
    const payload = await readState(input.state);
    if (!payload) return reject("bad_state");
    if (payload.iat > now() + clockSkewMs || now() > payload.exp) return reject("expired");
    const [cookieNonce = "", verifier = ""] = (input.cookieValue ?? "").split(".");
    const a = Buffer.from(cookieNonce);
    const b = Buffer.from(payload.nonce);
    if (!verifier || a.length !== b.length || !timingSafeEqual(a, b)) return reject("bad_nonce");
    const key = canonicalKey(payload.key);
    let sessionKey: ConnectionKey;
    try {
      sessionKey = canonicalKey({ ...key, tenantId: input.session.tenantId, subject: input.session.subject });
    } catch {
      return reject("session_mismatch");
    }
    if (!sameKey(sessionKey, key) || input.session.actorId !== payload.actor) return reject("session_mismatch");
    const strategy = strategyFor(key.provider);
    if ((await input.authorize({ key: copyKey(key), actorId: payload.actor, purpose: payload.purpose, reconnect: payload.target !== null })) !== true) {
      return reject("not_authorized");
    }
    // The client is resolved, and checked against the signed one, before the nonce or the code is used.
    const client = await clientFor(key, payload.clientId, payload.purpose);
    const nonce = payload.nonce;
    const targetHolds = (doc: ConnectionDoc | null): boolean =>
      payload.target === null
        ? !doc?.record
        : doc?.record?.grantRevision === payload.target.grantRevision && doc.record.accountId === payload.target.accountId;

    const claimed = await mutate<ConnectRejection | "claimed">(key, (stored, at) => {
      const doc = stored ?? emptyDoc(key);
      if (doc.retiredAt !== null) return { result: "retired" };
      pruneConnects(doc, at, clockSkewMs);
      if (doc.connects[nonce]) return { result: "replayed" };
      if (at > payload.exp) return { result: "too_late" };
      if (!targetHolds(doc)) return { result: "target_changed" };
      doc.connects[nonce] = { exp: payload.exp, phase: "open", credentialId: null };
      return { result: "claimed", write: doc, notAfter: payload.exp };
    });
    if (claimed !== "claimed") return reject(claimed instanceof WriteRefusal ? (claimed.reason === "expired" ? "too_late" : claimed.reason) : claimed);

    const abandon = async (): Promise<void> => {
      await mutate<null>(key, (doc) => {
        if (!doc || doc.connects[nonce]?.phase !== "open") return { result: null };
        closeConnect(doc, nonce);
        return { result: null, write: doc };
      });
    };

    let tokens: TokenResponse;
    try {
      const signal = AbortSignal.timeout(leaseMs);
      tokens = snapshotTokens(strategy.exchangeCode
        ? await strategy.exchangeCode({ code: input.code, codeVerifier: verifier, redirectUri: payload.redirectUri, client, fetch: fetchImpl, signal })
        : await tokenRequest(
            fetchImpl,
            strategy.oauth.tokenUrl,
            {
              grant_type: "authorization_code",
              code: input.code,
              redirect_uri: payload.redirectUri,
              code_verifier: verifier,
              client_id: client.clientId,
              client_secret: client.clientSecret,
            },
            signal,
          ));
    } catch {
      await abandon();
      return reject("retry_connect");
    }
    const ids = { credentialId: randomUUID(), grantRevision: randomUUID() };
    const receivedAt = now();
    let credential: SealedCredential;
    try {
      credential = await sealTokens(key, ids, tokens, null, receivedAt);
    } catch (error) {
      await abandon();
      throw error;
    }
    const saved = await mutate<"saved" | "retired" | "too_late">(key, (doc) => {
      if (!doc || doc.retiredAt !== null) return { result: "retired" };
      if (doc.connects[nonce]?.phase !== "open") return { result: "too_late" };
      doc.credentials[ids.credentialId] = credential;
      doc.connects[nonce] = { exp: payload.exp, phase: "open", credentialId: ids.credentialId };
      return { result: "saved", write: doc };
    });
    if (saved !== "saved") return reject(saved instanceof WriteRefusal ? "too_late" : saved);

    const identity = await identify(strategy, client, tokens.accessToken);
    if (identity === "unavailable" || !identity.active || !identity.accountId) {
      await abandon();
      return reject("retry_connect");
    }
    const accountId = identity.accountId;
    if (payload.target && payload.target.accountId !== accountId) {
      await abandon();
      return reject("account_changed");
    }
    const scopes = normalizeScopes(identity.grantedScopes) ?? credential.scopes;
    const committed = await mutate<ConnectRejection | "committed">(
      key,
      (doc, at) => {
        if (!doc || doc.retiredAt !== null) return { result: "retired" };
        const attempt = doc.connects[nonce];
        if (attempt?.phase !== "open" || attempt.credentialId !== ids.credentialId) return { result: "replayed" };
        if (!targetHolds(doc)) return { result: "target_changed" };
        // The reconnect replaces the grant: its credential, and any refresh in flight for it, go.
        const previous = doc.record?.credentialId;
        if (previous) delete doc.credentials[previous];
        if (doc.refresh?.credentialId) delete doc.credentials[doc.refresh.credentialId];
        doc.refresh = null;
        doc.unanswered = null;
        // The previous grant releases its run, but purge still observes its quiet period.
        clearRunForGrantChange(doc, at);
        doc.generation += 1;
        const ticket = (doc.record?.proofAsked ?? 0) + 1;
        doc.record = {
          state: "live",
          reason: null,
          accountId,
          clientId: payload.clientId,
          grantRevision: ids.grantRevision,
          credentialId: ids.credentialId,
          grantedScopes: scopes,
          proof: { result: "proved", at, credentialId: ids.credentialId },
          proofFailedAt: null,
          proofAsked: ticket,
          proofAnswered: ticket,
          stateSince: at,
        };
        doc.connects[nonce] = { exp: payload.exp, phase: "closed", credentialId: null };
        return { result: "committed", write: doc, bind: { accountId } };
      },
    );
    if (committed !== "committed") {
      await abandon();
      return reject(committed instanceof WriteRefusal ? (committed.reason === "expired" ? "too_late" : committed.reason) : committed);
    }
    return { status: "connected", key, accountId, grantRevision: ids.grantRevision };
  }

  /** The record and its credential, or the error that says why no token can be returned. */
  function admitted(key: ConnectionKey, doc: ConnectionDoc | null, expect: { grantRevision: string; accountId: string } | "any") {
    if (!doc) throw new ConnectionError("not_connected", key.connectionId);
    if (doc.retiredAt !== null) throw new ConnectionError("revoked", key.connectionId);
    const record = doc.record;
    if (!record) throw new ConnectionError("not_connected", key.connectionId);
    if (expect !== "any" && (record.grantRevision !== expect.grantRevision || record.accountId !== expect.accountId)) {
      throw new ConnectionError("grant_changed", key.connectionId);
    }
    if (record.state !== "live") throw new ConnectionError("needs_reconnect", record.reason ?? undefined);
    const credential = record.credentialId ? doc.credentials[record.credentialId] : undefined;
    if (!credential) throw new ConnectionError("not_connected", key.connectionId);
    return { record, credential };
  }

  const isCurrent = (doc: ConnectionDoc | null, credentialId: string): doc is ConnectionDoc =>
    Boolean(doc && doc.retiredAt === null && doc.record?.state === "live" && doc.record.credentialId === credentialId);

  /**
   * Asks the provider about the credential the record points at and records the answer. Each
   * check takes a ticket first; an answer is written only if no check that was asked later has
   * already been answered, whichever arrives first.
   */
  async function proveCurrent(key: ConnectionKey, strategy: ProviderStrategy, credential: SealedCredential, accountId: string, clientId: string, canRefresh: boolean) {
    const client = await clientFor(key, clientId, "token");
    const token = await open(credential.accessToken, binding(key, credential, "access_token"));
    const ticket = await mutate<number | null>(key, (doc) => {
      if (!isCurrent(doc, credential.credentialId)) return { result: null };
      doc.record!.proofAsked += 1;
      return { result: doc.record!.proofAsked, write: doc };
    });
    if (ticket === null || ticket instanceof WriteRefusal) return { outcome: "stale" as const, token };
    const identity = await identify(strategy, client, token);
    const outcome: "proved" | "inactive" | "mismatch" | "unavailable" =
      identity === "unavailable" ? "unavailable" : !identity.active ? "inactive" : identity.accountId === accountId ? "proved" : "mismatch";
    const written = await mutate<boolean>(key, (doc, at) => {
      if (!isCurrent(doc, credential.credentialId) || doc.record!.proofAnswered >= ticket) return { result: false };
      const record = doc.record!;
      record.proofAnswered = ticket;
      if (outcome === "unavailable") {
        record.proofFailedAt = at;
      } else {
        record.proof = { result: outcome, at, credentialId: credential.credentialId };
        if (outcome === "proved") {
          const scopes = identity === "unavailable" ? null : normalizeScopes(identity.grantedScopes);
          if (scopes) record.grantedScopes = scopes;
        }
        if (outcome === "mismatch") needsReconnect(doc, "account_mismatch", at);
        if (outcome === "inactive" && !canRefresh) needsReconnect(doc, "token_inactive", at);
      }
      return { result: true, write: doc };
    });
    return { outcome: written === true ? outcome : ("stale" as const), token };
  }

  async function accessToken(key: ConnectionKey, expected: { grantRevision: string; accountId: string }, runGeneration?: number): Promise<AccessToken> {
    // Checked and copied before the first await: a caller cannot omit or later change what it was admitted for.
    const expect = { grantRevision: text(expected?.grantRevision, "expect.grantRevision"), accountId: text(expected?.accountId, "expect.accountId") };
    sealer();
    const strategy = strategyFor(key.provider);
    const kind = strategy.oauth.refreshTokens;
    const maxUnanswered = typeof kind === "object" ? kind.rotating.maxUnanswered ?? Number.POSITIVE_INFINITY : Number.POSITIVE_INFINITY;
    const backoffMs = typeof kind === "object" ? kind.rotating.backoffMs ?? (kind.rotating.maxUnanswered === undefined ? 30_000 : 0) : 0;
    const openToken = async (credential: SealedCredential): Promise<AccessToken> => {
      const accessToken = await open(credential.accessToken, binding(key, credential, "access_token"));
      // Opening can be slow: a token that expired meanwhile is not handed out.
      if (credential.expiresAt !== null && credential.expiresAt <= now()) throw new ConnectionError("provider_unavailable", key.provider);
      return { accessToken, expiresAt: credential.expiresAt, credentialId: credential.credentialId };
    };
    const usable = (record: ConnectionRecord, credential: SealedCredential, at: number): boolean =>
      record.proof.result === "proved" && record.proof.credentialId === credential.credentialId && (credential.expiresAt === null || credential.expiresAt > at);
    /** After a refresh that did not finish: the token the record serves now, if it may still be served. Read again, never remembered. */
    const fallback = async (): Promise<AccessToken> => {
      const { record, credential } = admitted(key, (await read(key))?.doc ?? null, expect);
      if (!usable(record, credential, now())) throw new ConnectionError("provider_unavailable", key.provider);
      return openToken(credential);
    };

    let retriedExpiredCandidate = false;
    const started = now();
    for (let round = 0; round < MAX_TOKEN_ROUNDS && now() - started <= 4 * leaseMs; round += 1) {
      const stored = await read(key);
      const { record, credential } = admitted(key, stored?.doc ?? null, expect);
      const at = now();
      const proved = record.proof.result === "proved" && record.proof.credentialId === credential.credentialId;
      const expired = credential.expiresAt !== null && credential.expiresAt <= at;
      const due =
        !proved ||
        (credential.expiresAt !== null && credential.expiresAt - at <= skewMs) ||
        (credential.expiresAt === null && credential.refreshToken !== null && at - credential.savedAt > unknownExpiryMs);
      if (!due && !expired) return openToken(credential);

      const canRefresh = kind !== "none" && credential.refreshToken !== null;
      if (!canRefresh) {
        if (expired) {
          await mutate<null>(key, (doc, t) => {
            if (!isCurrent(doc, credential.credentialId)) return { result: null };
            needsReconnect(doc, "access_expired", t);
            return { result: null, write: doc };
          });
          continue;
        }
        if (proved) return openToken(credential);
        const proof = await proveCurrent(key, strategy, credential, record.accountId, record.clientId, false);
        if (proof.outcome === "unavailable") throw new ConnectionError("provider_unavailable", key.provider);
        continue;
      }

      type Begin =
        | { status: "owner"; generation: number; basis: SealedCredential | null }
        | { status: "resume"; generation: number; candidate: SealedCredential }
        | { status: "busy"; until: number }
        | { status: "stale" }
        | { status: "backoff" }
        | { status: "displaced" };
      const begin = await mutate<Begin>(key, (doc, t) => {
        if (!isCurrent(doc, credential.credentialId)) return { result: { status: "stale" } };
        // A sync run that lost its lease does not start a refresh.
        if (runGeneration !== undefined && !(doc.run?.generation === runGeneration && t < doc.run.expiresAt)) return { result: { status: "displaced" } };
        const attempt = doc.refresh;
        const held = attempt?.credentialId ? doc.credentials[attempt.credentialId] : undefined;
        if (attempt?.phase === "saved" && held) {
          // A saved token that expired before it could be proved is refreshed again from its own refresh token.
          const dead = held.expiresAt !== null && held.expiresAt <= t;
          if (!dead || held.refreshToken === null) {
            // One caller proves a saved token at a time. A later prover takes a new generation, so
            // an earlier one that answers afterwards cannot publish.
            if (t < attempt.expiresAt) return { result: { status: "busy", until: attempt.expiresAt } };
            doc.generation += 1;
            doc.refresh = { ...attempt, generation: doc.generation, expiresAt: t + leaseMs };
            return { result: { status: "resume", generation: doc.generation, candidate: held }, write: doc };
          }
        } else if (attempt && t < attempt.expiresAt) {
          return { result: { status: "busy", until: attempt.expiresAt } };
        }
        const basis = held ?? null;
        const counted = basis?.credentialId ?? credential.credentialId;
        const unanswered = doc.unanswered?.credentialId === counted ? doc.unanswered.count : 0;
        if (unanswered >= maxUnanswered) {
          if (basis) delete doc.credentials[basis.credentialId];
          doc.refresh = null;
          needsReconnect(doc, "refresh_unanswered", t);
          return { result: { status: "stale" }, write: doc };
        }
        if (backoffMs > 0 && unanswered > 0 && doc.unanswered?.lastAt !== undefined && t < doc.unanswered.lastAt + Math.min(backoffMs * 2 ** (unanswered - 1), 15 * 60_000)) {
          return { result: { status: "backoff" } };
        }
        doc.generation += 1;
        doc.refresh = { generation: doc.generation, phase: "claimed", sourceCredentialId: credential.credentialId, credentialId: basis?.credentialId ?? null, expiresAt: t + leaseMs };
        return { result: { status: "owner", generation: doc.generation, basis }, write: doc };
      });
      if (begin instanceof WriteRefusal || begin.status === "stale") continue;
      if (begin.status === "displaced") throw new ConnectionError("run_displaced", key.connectionId);
      // An earlier submission got no answer: wait before sending again, and serve the current token if it is still good.
      if (begin.status === "backoff") return fallback();
      if (begin.status === "busy") {
        // Look again soon: the owner usually finishes long before its lease ends.
        await sleep(Math.max(1, Math.min(pollMs, begin.until - now())));
        continue;
      }
      const generation = begin.generation;
      const owns = (doc: ConnectionDoc | null, phase: RefreshAttempt["phase"]): doc is ConnectionDoc =>
        isCurrent(doc, credential.credentialId) && doc.refresh?.generation === generation && doc.refresh.phase === phase;
      const client = await clientFor(key, record.clientId, "token");

      let candidate!: SealedCredential;
      let candidateToken: string;
      if (begin.status === "resume") {
        candidate = begin.candidate;
        candidateToken = await open(candidate.accessToken, binding(key, candidate, "access_token"));
      } else {
        // The credential whose refresh token is submitted: the served one, or a saved successor that expired unproved.
        const basis = begin.basis ?? credential;
        const chained = begin.basis !== null;
        const refreshToken = await open(basis.refreshToken!, binding(key, basis, "refresh_token"));
        // The submission is counted, durably, before it is made. A worker that lost its lease does not send.
        const sent = await mutate<{ previous: ConnectionDoc["unanswered"] } | false>(key, (doc, t) => {
          // Checked again at the last write before the provider is called: a run displaced since the claim gives it up.
          if (runGeneration !== undefined && owns(doc, "claimed") && !(doc.run?.generation === runGeneration && t < doc.run.expiresAt)) {
            // A saved successor stays reachable under its attempt.
            doc.refresh = chained ? { ...doc.refresh!, phase: "saved", expiresAt: t } : null;
            return { result: false, write: doc };
          }
          if (!owns(doc, "claimed") || t >= doc.refresh!.expiresAt) return { result: false };
          const leaseEnds = doc.refresh!.expiresAt;
          doc.refresh!.phase = "sent";
          const previous = doc.unanswered?.credentialId === basis.credentialId ? doc.unanswered : null;
          doc.unanswered = { credentialId: basis.credentialId, count: (previous?.count ?? 0) + 1, lastAt: t };
          // The send is permitted only while both the refresh lease and, for a sync run, the run lease hold at commit.
          return { result: { previous }, write: doc, notAfter: Math.min(leaseEnds, runGeneration !== undefined ? doc.run!.expiresAt : Number.POSITIVE_INFINITY) - 1 };
        });
        if (!sent || sent instanceof WriteRefusal) continue;

        let tokens: TokenResponse;
        try {
          const signal = AbortSignal.timeout(Math.floor(leaseMs * 0.8));
          tokens = snapshotTokens(strategy.refresh
            ? await strategy.refresh({ refreshToken, client, fetch: fetchImpl, signal })
            : await tokenRequest(
                fetchImpl,
                strategy.oauth.tokenUrl,
                { grant_type: "refresh_token", refresh_token: refreshToken, client_id: client.clientId, client_secret: client.clientSecret },
                signal,
              ));
        } catch (error) {
          const errorClass = classify(strategy, error);
          // One conditional write settles the attempt: its end, the count, and any state change.
          const settled = await mutate<boolean>(key, (doc, t) => {
            if (!owns(doc, "sent")) return { result: false };
            if (errorClass === "transient") doc.unanswered = sent.previous;
            if (errorClass === "terminal") {
              if (chained) delete doc.credentials[basis.credentialId];
              doc.refresh = null;
              needsReconnect(doc, "refresh_rejected", t);
            } else {
              // A saved successor is kept under its attempt, to be tried again.
              doc.refresh = chained ? { ...doc.refresh!, phase: "saved", expiresAt: t } : null;
            }
            return { result: true, write: doc };
          });
          if (settled !== true || errorClass === "terminal") continue;
          return fallback();
        }
        const ids = { credentialId: randomUUID(), grantRevision: credential.grantRevision };
        const receivedAt = now();
        candidateToken = tokens.accessToken;
        // The provider has answered and may have retired the old refresh token. A sealer or store
        // error here would lose the only copy of the new one, so sealing and saving are tried again.
        let saved: boolean | WriteRefusal = false;
        for (let attempt = 1; ; attempt += 1) {
          try {
            const sealedCandidate = await sealTokens(key, ids, tokens, refreshToken, receivedAt);
            candidate = sealedCandidate;
            saved = await mutate<boolean>(key, (doc, t) => {
              if (!owns(doc, "sent")) return { result: false };
              if (chained) delete doc.credentials[basis.credentialId];
              doc.credentials[sealedCandidate.credentialId] = sealedCandidate;
              doc.refresh = { ...doc.refresh!, phase: "saved", credentialId: sealedCandidate.credentialId, expiresAt: t + leaseMs };
              doc.unanswered = null;
              return { result: true, write: doc };
            });
            break;
          } catch (error) {
            if (attempt >= saveAttempts || (error instanceof ConnectionError && error.code === "tenant_boundary")) throw error;
            await sleep(Math.min(100 * 2 ** (attempt - 1), 2000));
          }
        }
        if (saved !== true) continue;
      }

      const identity = await identify(strategy, client, candidateToken);
      const ownsSaved = (doc: ConnectionDoc | null): doc is ConnectionDoc => owns(doc, "saved") && doc.refresh!.credentialId === candidate.credentialId;
      if (identity === "unavailable") {
        // Nothing is recorded on the record: the question was about the new token, not the one it serves.
        // The proving lease is given up so the next caller can ask again at once.
        const released = await mutate<boolean>(key, (doc, t) => {
          if (!ownsSaved(doc)) return { result: false };
          doc.refresh!.expiresAt = t;
          return { result: true, write: doc };
        });
        if (released !== true) continue;
        return fallback();
      }
      const definite: ProofResult = !identity.active ? "inactive" : identity.accountId === record.accountId ? "proved" : "mismatch";
      const expiredDuringProof = candidate.expiresAt !== null && candidate.expiresAt <= now();
      const published = await mutate<boolean | "expired_candidate">(key, (doc, t) => {
        if (!ownsSaved(doc)) return { result: false };
        if (definite === "inactive" && candidate.refreshToken !== null && expiredDuringProof) {
          // Keep the rotated refresh token reachable. The next claim uses it as its basis.
          return { result: "expired_candidate" };
        }
        const row = doc.record!;
        doc.refresh = null;
        if (definite !== "proved") {
          // The answer is about the new token. The proof recorded for the served credential stays as it is.
          delete doc.credentials[candidate.credentialId];
          needsReconnect(doc, definite === "mismatch" ? "account_mismatch" : "refreshed_token_inactive", t);
          return { result: false, write: doc };
        }
        delete doc.credentials[credential.credentialId];
        doc.unanswered = null;
        row.credentialId = candidate.credentialId;
        row.proofAsked += 1;
        row.proofAnswered = row.proofAsked;
        row.proof = { result: "proved", at: t, credentialId: candidate.credentialId };
        row.proofFailedAt = null;
        const scopes = normalizeScopes(identity.grantedScopes) ?? candidate.scopes;
        if (scopes) row.grantedScopes = scopes;
        return { result: true, write: doc };
      });
      if (published === "expired_candidate") {
        if (retriedExpiredCandidate) throw new ConnectionError("provider_unavailable", key.provider);
        retriedExpiredCandidate = true;
      }
      if (published !== true) continue;
      if (candidate.expiresAt !== null && candidate.expiresAt <= now()) continue;
      return { accessToken: candidateToken, expiresAt: candidate.expiresAt, credentialId: candidate.credentialId };
    }
    // A slow final attempt may already have changed the grant or required reconnect.
    admitted(key, (await read(key))?.doc ?? null, expect);
    throw new ConnectionError("contention", key.connectionId);
  }

  async function verify(key: ConnectionKey): Promise<"proved" | "inactive" | "mismatch" | "unavailable" | "stale"> {
    sealer();
    const strategy = strategyFor(key.provider);
    const stored = await read(key);
    const { record, credential } = admitted(key, stored?.doc ?? null, "any");
    const canRefresh = strategy.oauth.refreshTokens !== "none" && credential.refreshToken !== null;
    return (await proveCurrent(key, strategy, credential, record.accountId, record.clientId, canRefresh)).outcome;
  }

  /** A classifier that throws, or returns something else, counts as no usable answer. */
  const classify = (strategy: ProviderStrategy, error: unknown): ErrorClass => {
    try {
      const result = (strategy.classifyError ?? defaultClassify)(error);
      return result === "terminal" || result === "transient" ? result : "ambiguous";
    } catch {
      return "ambiguous";
    }
  };

  async function disconnect(key: ConnectionKey): Promise<DisconnectResult> {
    const strategy = strategyFor(key.provider);
    const result = await mutate<DisconnectResult>(key, (stored, at) => {
      const doc = stored ?? emptyDoc(key);
      if (doc.retiredAt !== null) return { result: { status: "already_retired", revocation: doc.revocation?.status ?? null } };
      const record = doc.record;
      const proved = record?.credentialId && record.proof.result === "proved" && record.proof.credentialId === record.credentialId ? doc.credentials[record.credentialId] : undefined;
      doc.revocation = record
        ? {
            status: strategy.revoke && proved ? "pending" : "unsupported",
            // Only the access token was proved to be this account's. The refresh token is kept
            // for revocation only when the provider guarantees it belongs to the same grant.
            credential: strategy.revoke && proved ? { ...proved, refreshToken: strategy.oauth.refreshTokenSameGrant === true ? proved.refreshToken : null } : null,
            accountId: record.accountId,
            clientId: record.clientId,
            startedAt: at,
            deadlineAt: at + revocationDeadlineMs,
            attempts: 0,
            reason: null,
          }
        : null;
      doc.retiredAt = at;
      // Higher than any run's generation: purge hands it to the sink to bar writes still in flight.
      doc.generation += 1;
      // The run's lease was set by another instance's clock, so the quiet period allows for the skew.
      clearRunForGrantChange(doc, at);
      doc.credentials = {};
      doc.refresh = null;
      doc.unanswered = null;
      doc.hints = {};
      doc.receipts = {};
      if (record) record.credentialId = null;
      for (const nonce of Object.keys(doc.connects)) doc.connects[nonce] = { exp: doc.connects[nonce]!.exp, phase: "closed", credentialId: null };
      return { result: { status: "retired", revocation: doc.revocation?.status ?? null }, write: doc };
    });
    if (result instanceof WriteRefusal) throw new ConnectionError("contention", key.connectionId);
    if (result.revocation !== "pending" || !options.sealer) return result;
    let after: Revocation["status"] | "none" = "pending";
    for (let attempt = 1; attempt <= revocationAttempts && after === "pending"; attempt += 1) {
      if (attempt > 1) await sleep(revocationBackoffMs * 2 ** (attempt - 2));
      after = await revoke(key).catch((error: unknown) => {
        if (error instanceof ConnectionError && error.code === "tenant_boundary") throw error;
        return "pending" as const;
      });
    }
    if (after === "pending") retryRevocationLater(key, 60_000);
    return { status: result.status, revocation: after === "none" ? null : after };
  }

  const revocationTimers = new Set<string>();
  /** Keeps trying a pending revocation from this process, doubling the wait up to an hour, until it ends. One chain per connection. */
  function retryRevocationLater(key: ConnectionKey, delayMs: number, chained = false): void {
    const id = keyText(key);
    if (!chained) {
      if (revocationTimers.has(id)) return;
      revocationTimers.add(id);
    }
    const next = Math.min(delayMs * 2, 60 * 60_000);
    schedule(() => {
      revoke(key).then(
        (status) => {
          if (status === "pending") retryRevocationLater(key, next, true);
          else revocationTimers.delete(id);
        },
        () => retryRevocationLater(key, next, true),
      );
    }, delayMs);
  }

  /**
   * Ends a revocation that is past its deadline and deletes the credential kept for it. Needs no
   * sealer, so any process that touches the connection does it.
   */
  async function expireRevocation(key: ConnectionKey, doc: ConnectionDoc | null): Promise<ConnectionDoc | null> {
    const pending = doc?.revocation;
    // The deadline was fixed by the instance that disconnected; another instance allows for the clock skew.
    if (!doc || pending?.status !== "pending" || now() <= pending.deadlineAt + clockSkewMs) return doc;
    await mutate<null>(key, (current, at) => {
      const revocation = current?.revocation;
      if (!current || revocation?.status !== "pending" || at <= revocation.deadlineAt + clockSkewMs) return { result: null };
      current.revocation = { ...revocation, status: "abandoned", credential: null, reason: "deadline" };
      return { result: null, write: current };
    });
    return (await read(key))?.doc ?? null;
  }

  async function revoke(key: ConnectionKey): Promise<Revocation["status"] | "none"> {
    const strategy = strategyFor(key.provider);
    const stored = await read(key);
    const pending = stored?.doc.revocation;
    if (!pending) return "none";
    if (pending.status !== "pending" || !pending.credential) return pending.status;
    const startedAt = pending.startedAt;
    const settle = async (outcome: "done" | "abandoned" | "retry", reason: string | null) => {
      const written = await mutate<Revocation["status"] | "none">(key, (doc) => {
        const current = doc?.revocation;
        if (!doc || !current) return { result: "none" };
        if (current.status !== "pending" || current.startedAt !== startedAt) return { result: current.status };
        if (outcome === "retry") {
          current.attempts += 1;
        } else {
          current.status = outcome;
          current.credential = null;
          current.reason = reason;
        }
        return { result: current.status, write: doc };
      });
      return written instanceof WriteRefusal ? "pending" : written;
    };
    if (now() > pending.deadlineAt + clockSkewMs) return settle("abandoned", "deadline");
    if (!strategy.revoke) return settle("abandoned", "unsupported");
    const credential = pending.credential;
    const accessToken = await open(credential.accessToken, binding(key, credential, "access_token"));
    const refreshToken = credential.refreshToken === null ? null : await open(credential.refreshToken, binding(key, credential, "refresh_token"));
    const client = await clientFor(key, pending.clientId, "revoke");
    // Checked again right before the call: another worker may have ended the revocation meanwhile.
    const still = (await read(key))?.doc.revocation;
    if (!still || still.status !== "pending" || still.startedAt !== startedAt) return still?.status ?? "none";
    try {
      await strategy.revoke({ accessToken, refreshToken, accountId: pending.accountId, client, fetch: fetchImpl, signal: AbortSignal.timeout(leaseMs) });
    } catch (error) {
      return classify(strategy, error) === "terminal" ? settle("abandoned", "rejected") : settle("retry", null);
    }
    return settle("done", null);
  }

  async function purge(key: ConnectionKey, input: Parameters<ConnectionHandle["purge"]>[0]): Promise<PurgeResult> {
    const refusal = (doc: ConnectionDoc | null, at: number): PurgeResult | null => {
      if (!doc) return { status: "refused", reason: "not_found" };
      if (doc.purgedAt !== null) return { status: "already_purged" };
      if (doc.retiredAt === null) return { status: "refused", reason: "not_disconnected" };
      if (doc.revocation?.status === "pending") return { status: "refused", reason: "revocation_pending" };
      if (doc.quietUntil !== null && at < doc.quietUntil) return { status: "refused", reason: "run_in_flight" };
      return null;
    };
    const before = await expireRevocation(key, (await read(key))?.doc ?? null);
    const first = refusal(before, now());
    if (first || !before) return first ?? { status: "refused", reason: "not_found" };
    await input.purgeResources(copyKey(key), { generation: before.generation });
    const result = await mutate<PurgeResult>(key, (doc, at) => {
      const refused = refusal(doc, at);
      if (refused || !doc) return { result: refused ?? { status: "refused", reason: "not_found" } };
      doc.purgedAt = at;
      doc.record = null;
      doc.credentials = {};
      doc.connects = {};
      doc.hints = {};
      doc.receipts = {};
      doc.cursor = null;
      doc.lastRun = null;
      if (doc.revocation) doc.revocation = { ...doc.revocation, credential: null, accountId: "" };
      return { result: { status: "purged" }, write: doc };
    });
    if (result instanceof WriteRefusal) throw new ConnectionError("contention", key.connectionId);
    return result;
  }

  async function runSync(key: ConnectionKey, input: Parameters<ConnectionHandle["runSync"]>[0]): Promise<RunResult> {
    sealer();
    const strategy = strategyFor(key.provider);
    const fetchResources = strategy.fetchResources;
    if (!fetchResources) throw new ConnectionError("invalid_strategy", `${key.provider} has no fetchResources`);
    const attempts = input.budget?.attempts ?? 3;
    const budgetMs = input.budget?.deadlineMs ?? 10 * 60_000;
    const backoffMs = input.budget?.backoffMs ?? 1000;
    if (!Number.isInteger(attempts) || attempts < 1 || attempts > 100) throw new ConnectionError("invalid_argument", "budget.attempts");
    for (const [name, value] of Object.entries({ deadlineMs: budgetMs, backoffMs })) {
      if (!Number.isFinite(value) || value < 0) throw new ConnectionError("invalid_argument", `budget.${name}`);
    }
    const sink = input.sink;
    const { record } = admitted(key, (await read(key))?.doc ?? null, "any");
    if (input.admit && (await input.admit(copyKey(key))) !== true) return { status: "not_admitted" };
    const expect = { grantRevision: record.grantRevision, accountId: record.accountId };
    const runId = randomUUID();

    const begun = await mutate<{ status: "started"; generation: number; cursor: string | null; startedAt: number } | { status: "busy" | "displaced" }>(key, (doc, at) => {
      if (!doc || doc.retiredAt !== null || doc.record?.state !== "live" || doc.record.grantRevision !== expect.grantRevision) return { result: { status: "displaced" } };
      if (doc.run && at < doc.run.expiresAt) return { result: { status: "busy" } };
      doc.generation += 1;
      const hints = Object.entries(doc.hints).map(([id, hint]) => ({ id, rev: hint.rev }));
      doc.run = { runId, generation: doc.generation, grantRevision: expect.grantRevision, startedAt: at, expiresAt: at + runLeaseMs, hints };
      return { result: { status: "started", generation: doc.generation, cursor: doc.cursor, startedAt: at }, write: doc };
    });
    if (begun instanceof WriteRefusal) throw new ConnectionError("contention", key.connectionId);
    if (begun.status !== "started") return { status: begun.status };
    const { generation, startedAt } = begun;
    const startCursor = begun.cursor;
    const deadline = startedAt + budgetMs;

    // The run owns the connection only while its lease is unexpired, on a live record of the grant it began with.
    const holds = (doc: ConnectionDoc | null, at: number): doc is ConnectionDoc =>
      Boolean(doc && doc.retiredAt === null && doc.run?.generation === generation && at < doc.run.expiresAt && doc.record?.grantRevision === expect.grantRevision);
    const holdsLive = (doc: ConnectionDoc | null, at: number): doc is ConnectionDoc => holds(doc, at) && doc.record?.state === "live";
    let leaseExpiresAt = startedAt + runLeaseMs;
    const dispatchTime = (): number => {
      const at = now();
      if (at >= leaseExpiresAt) throw new ConnectionError("run_displaced", key.connectionId);
      if (at > deadline) throw new BudgetSpent();
      return at;
    };
    const renew = async (): Promise<void> => {
      dispatchTime();
      const renewed = await mutate<number | null>(key, (doc, at) => {
        if (!holdsLive(doc, at)) return { result: null };
        if (at > deadline) throw new BudgetSpent();
        const leaseEnds = doc.run!.expiresAt;
        doc.run!.expiresAt = at + runLeaseMs;
        return { result: doc.run!.expiresAt, write: doc, notAfter: Math.min(leaseEnds - 1, deadline) };
      });
      if (renewed instanceof WriteRefusal && renewed.reason === "expired" && renewed.notAfter === deadline) throw new BudgetSpent();
      if (typeof renewed !== "number") throw new ConnectionError("run_displaced", key.connectionId);
      leaseExpiresAt = renewed;
    };
    const fail = async (error: string): Promise<RunResult> => {
      const recorded = await mutate<boolean>(key, (doc, at) => {
        if (!holds(doc, at)) return { result: false };
        const leaseEnds = doc.run!.expiresAt;
        doc.lastRun = { at, ok: false, fetched: 0, written: 0, error, failures: (doc.lastRun?.ok === false ? doc.lastRun.failures : 0) + 1 };
        doc.run = null;
        return { result: true, write: doc, notAfter: leaseEnds - 1 };
      });
      return recorded === true ? { status: "failed", error } : { status: "displaced" };
    };

    const fence = { runId, generation, grantRevision: expect.grantRevision };
    let lastError = "fetch_failed";

    for (let attempt = 0; attempt < attempts; attempt += 1) {
      if (attempt > 0) {
        const wait = Math.min(backoffMs * 2 ** (attempt - 1), 60_000);
        if (now() + wait > deadline) break;
        await sleep(wait);
      }
      try {
        // A displaced run neither starts a refresh nor uses a token it was handed.
        await renew();
        dispatchTime();
        const token = await accessToken(key, expect, generation);
        await renew();
        const totals = { fetched: 0, written: 0, unchanged: 0, rejected: 0, deferred: 0 };
        let complete = true;
        let pageIndex = 0;
        let strategyCursor: string | undefined;
        const prior = startCursor === null ? Number.NaN : Date.parse(startCursor);
        // Only the runtime's canonical timestamp format participates in timestamp fallback.
        const priorTimestamp = Number.isFinite(prior) && new Date(prior).toISOString() === startCursor;
        let newest = priorTimestamp && prior <= startedAt ? prior : 0;
        const pages = fetchResources({ key: copyKey(key), accountId: expect.accountId, accessToken: token.accessToken, cursor: startCursor, fetch: fetchImpl, signal: AbortSignal.timeout(Math.max(1, deadline - dispatchTime())) });
        const iterator = pages[Symbol.asyncIterator]();
        let finished = false;
        try {
          while (true) {
            dispatchTime();
            const step = await iterator.next();
            if (step.done) {
              finished = true;
              break;
            }
            const page = step.value;
            const resources: readonly Resource[] = Object.freeze(deserialize(serialize(page.resources)) as Resource[]);
            const cursor = page.cursor;
            if (cursor !== undefined) strategyCursor = cursor;
            for (const resource of resources) {
              const value = resource.occurredAt.getTime();
              if (Number.isFinite(value) && value <= startedAt && value > newest) newest = value;
            }
            await renew();
            if (resources.length === 0) continue;
            dispatchTime();
            const outcome = await sink.write(resources, { key: copyKey(key), accountId: expect.accountId, fence: { ...fence }, pageIndex });
            // The sink has seen a later generation for this connection: this run was displaced.
            if (outcome.fenced === true) return { status: "displaced" };
            pageIndex += 1;
            const given = [outcome.written, outcome.unchanged ?? 0, outcome.rejected ?? 0, outcome.deferred ?? 0];
            const valid = given.every((value) => typeof value === "number" && Number.isInteger(value) && value >= 0);
            const count = (value: number | undefined): number => (typeof value === "number" && Number.isInteger(value) && value > 0 ? value : 0);
            const counted = { written: count(outcome.written), unchanged: count(outcome.unchanged), rejected: count(outcome.rejected), deferred: count(outcome.deferred) };
            totals.fetched += resources.length;
            totals.written += counted.written;
            totals.unchanged += counted.unchanged;
            totals.rejected += counted.rejected;
            totals.deferred += counted.deferred;
            // Every resource must be accounted for as stored, now or before, or the page is not done.
            // Each resource is counted exactly once, and all of them as stored, or the page is not done.
            const sum = counted.written + counted.unchanged + counted.rejected + counted.deferred;
            if (!valid || sum !== resources.length || counted.written + counted.unchanged !== resources.length) complete = false;
          }
        } finally {
          if (!finished) {
            try {
              await iterator.return?.();
            } catch {
              // The original failure or displacement determines the run outcome and retry policy.
            }
          }
        }
        if (now() > deadline) throw new BudgetSpent();
        const next = strategyCursor ?? (newest > 0 ? new Date(newest).toISOString() : startCursor ?? new Date(startedAt).toISOString());
        const completed = await mutate<{ cursor: string | null } | null>(key, (doc, at) => {
          if (!holdsLive(doc, at)) return { result: null };
          if (at > deadline) throw new BudgetSpent();
          const leaseEnds = doc.run!.expiresAt;
          if (complete) {
            // Exactly the hints this run saw at its start; one stamped since, or re-stamped, stays.
            for (const seen of doc.run!.hints) if (doc.hints[seen.id]?.rev === seen.rev) delete doc.hints[seen.id];
            doc.cursor = next;
          }
          doc.lastRun = { at, ok: true, fetched: totals.fetched, written: totals.written, error: null, failures: 0 };
          doc.run = null;
          return { result: { cursor: doc.cursor }, write: doc, notAfter: Math.min(leaseEnds - 1, deadline) };
        });
        if (completed instanceof WriteRefusal && completed.reason === "expired" && completed.notAfter === deadline) throw new BudgetSpent();
        if (completed === null || completed instanceof WriteRefusal) return { status: "displaced" };
        return { status: "completed", complete, ...totals, cursor: completed.cursor };
      } catch (error) {
        if (error instanceof BudgetSpent) {
          lastError = "deadline";
          break;
        }
        if (error instanceof ConnectionError) {
          if (error.code === "tenant_boundary") throw error;
          if (error.code === "run_displaced") return { status: "displaced" };
          lastError = error.code;
          if (error.code !== "provider_unavailable") break;
        } else {
          const errorClass = classify(strategy, error);
          lastError = errorClass === "terminal" ? "fetch_rejected" : "fetch_failed";
          if (errorClass === "terminal") break;
        }
      }
    }
    return fail(lastError);
  }

  async function intake(input: { endpointId: string; request: WebhookRequest }): Promise<IntakeResult> {
    // Read once: authentication and routing use the same endpoint id.
    const endpointId = text(input.endpointId, "endpointId");
    const request = input.request;
    const hosts = options.hosts;
    const { endpoint: findEndpoint, route } = hosts;
    if (!findEndpoint || !route) throw new ConnectionError("not_configured", "intake needs hosts.endpoint and hosts.route");
    const found = await findEndpoint.call(hosts, endpointId);
    if (!found) return { status: "rejected", reason: "unknown_endpoint" };
    const endpoint = { provider: text(found.provider, "endpoint.provider"), clientId: text(found.clientId, "endpoint.clientId"), secret: text(found.secret, "endpoint.secret") };
    const webhook = strategies.get(endpoint.provider)?.webhook;
    if (!webhook) return { status: "rejected", reason: "no_webhook" };
    let delivery: { deliveryId: string; signedAt: number; events: { accountId: string; hint: string }[] } | null = null;
    try {
      const verified = webhook.verify(request, endpoint.secret);
      // Copied at once: what is routed and stamped is what was verified.
      if (verified) {
        delivery = {
          deliveryId: String(verified.deliveryId),
          signedAt: Number(verified.signedAt),
          events: Array.from(verified.events, (event) => ({ accountId: String(event.accountId), hint: String(event.hint) })),
        };
      }
    } catch {
      delivery = null;
    }
    if (!delivery) return { status: "rejected", reason: "bad_signature" };
    if (!Number.isFinite(delivery.signedAt) || Math.abs(now() - delivery.signedAt) > webhook.toleranceMs) return { status: "rejected", reason: "stale" };
    if (!delivery.deliveryId || delivery.deliveryId.length > 200 || delivery.events.length > MAX_DELIVERY_EVENTS) return { status: "rejected", reason: "malformed" };
    let stamped = 0;
    let duplicates = 0;
    for (const [index, event] of delivery.events.entries()) {
      // A delivery id is unique per endpoint, not across endpoints.
      const id = JSON.stringify([endpointId, delivery.deliveryId, index]);
      const keys = await route.call(hosts, { endpointId, provider: endpoint.provider, clientId: endpoint.clientId, accountId: event.accountId });
      const seen = new Set<string>();
      // Every routed key is copied before the first store call, so none can be changed while another is stamped.
      const routedKeys = Array.from(keys).flatMap((routed) => {
        try {
          return [canonicalKey(routed)];
        } catch {
          return [];
        }
      });
      for (const key of routedKeys) {
        const routedText = keyText(key);
        if (seen.has(routedText) || key.provider !== endpoint.provider) continue;
        seen.add(routedText);
        const outcome = await mutate<"stamped" | "duplicate" | "skipped">(key, (doc, at) => {
          // The routing answer is checked against what the record can show: the connection must hold
          // this account, through this endpoint's client. Which tenant of a shared account an
          // endpoint serves is the application's decision.
          const record = doc?.record;
          if (!doc || doc.retiredAt !== null || !record || record.accountId !== event.accountId || record.clientId !== endpoint.clientId) return { result: "skipped" };
          // A receipt outlives the retry horizon by the clock skew allowance. Pending hints do not expire.
          for (const [receiptId, keepUntil] of Object.entries(doc.receipts)) if (keepUntil + clockSkewMs < at) delete doc.receipts[receiptId];
          if (doc.receipts[id] !== undefined) return { result: "duplicate" };
          doc.receipts[id] = at + webhook.retryHorizonMs;
          doc.hintSeq += 1;
          if (Object.keys(doc.hints).filter((hintId) => hintId !== "resync").length >= MAX_PENDING_HINTS) {
            // Past the cap, one marker stands for everything else that arrived.
            doc.hints.resync = { hint: "resync", at, rev: doc.hintSeq };
          } else {
            doc.hints[id] = { hint: event.hint.slice(0, MAX_HINT_LENGTH), at, rev: doc.hintSeq };
          }
          return { result: "stamped", write: doc };
        });
        if (outcome === "stamped") stamped += 1;
        if (outcome === "duplicate") duplicates += 1;
      }
    }
    return { status: "accepted", stamped, duplicates };
  }

  return {
    forTenant(tenantId, givenSubject) {
      // Copied now: a caller that reuses its subject object cannot change the scope afterwards.
      const scope = canonicalKey({ tenantId, connectionId: "scope", provider: "scope", subject: givenSubject });
      return {
        connection(provider, connectionId): ConnectionHandle {
          // Canonical and frozen here, once: every operation of this handle uses exactly these four values.
          const key = canonicalKey({ tenantId: scope.tenantId, connectionId, provider, subject: scope.subject });
          const load = async (): Promise<ConnectionView | null> => {
            const doc = await expireRevocation(key, (await read(key))?.doc ?? null);
            // A document that only holds connect attempts is not a connection yet.
            return doc && (doc.record || doc.retiredAt !== null) ? view(key, doc) : null;
          };
          return {
            key,
            load,
            async health(healthOptions = {}) {
              const current = await load();
              const requiredScopes = strategyFor(provider).oauth.requiredScopes;
              return current ? connectionHealth(current, now(), { ...healthOptions, ...(requiredScopes ? { requiredScopes } : {}) }) : null;
            },
            beginConnect: (input) => beginConnect(key, input),
            accessToken: (expect) => accessToken(key, expect),
            verify: () => verify(key),
            disconnect: () => disconnect(key),
            revoke: () => revoke(key),
            purge: (input) => purge(key, input),
            runSync: (input) => runSync(key, input),
            async hints() {
              const stored = await read(key);
              return Object.entries(stored?.doc.hints ?? {}).map(([id, hint]) => ({ id, hint: hint.hint, at: hint.at }));
            },
          };
        },
      };
    },
    completeConnect,
    intake,
  };
}
