import { createHash, createHmac, randomBytes, randomUUID, timingSafeEqual } from "node:crypto";

import { createAesGcmEnvelope } from "../connectors/index.js";
import { canonicalJsonV2 } from "../integrity/index.js";

export type MaybePromise<T> = T | Promise<T>;

export type Subject = { kind: "tenant" } | { kind: "user"; userId: string };

export interface ConnectionKey {
  tenantId: string;
  connectionId: string;
  provider: string;
  subject: Subject;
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
  unanswered: { credentialId: string; count: number } | null;
  generation: number;
}

export type WriteResult = "written" | "conflict" | "account_claimed" | "not_permitted";

export interface ConnectionStore {
  read(key: ConnectionKey): Promise<{ doc: ConnectionDoc; version: string } | null>;
  /**
   * Stores `doc` only if the stored version equals `expectedVersion` (null: nothing stored).
   * With `bind`, the same atomic step applies the application's rule for which tenant and
   * subject may hold `accountId`, and refuses with `account_claimed` or `not_permitted`.
   */
  write(
    key: ConnectionKey,
    doc: ConnectionDoc,
    expectedVersion: string | null,
    options?: { bind?: { accountId: string } },
  ): Promise<WriteResult>;
}

export interface SealBinding {
  key: ConnectionKey;
  credentialId: string;
  grantRevision: string;
  field: "access_token" | "refresh_token";
}

export interface Sealer {
  seal(plaintext: string, binding: SealBinding): Promise<string>;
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

export interface ProviderStrategy {
  provider: string;
  oauth: {
    authorizeUrl: string;
    tokenUrl: string;
    scopes: readonly string[];
    requiredScopes?: readonly string[];
    /** What a second submission of one refresh token does at this provider. */
    refreshTokens: "stable" | "none" | { rotating: { maxUnanswered: number } };
    extraAuthorizeParams?: Readonly<Record<string, string>>;
  };
  /** Which account this exact token belongs to. Throw when the provider cannot say. */
  identify(ctx: { accessToken: string; client: OAuthClient; fetch: typeof fetch; signal: AbortSignal }): Promise<Identity>;
  exchangeCode?(ctx: {
    code: string;
    codeVerifier: string;
    redirectUri: string;
    client: OAuthClient;
    fetch: typeof fetch;
    signal: AbortSignal;
  }): Promise<TokenResponse>;
  refresh?(ctx: { refreshToken: string; client: OAuthClient; fetch: typeof fetch; signal: AbortSignal }): Promise<TokenResponse>;
  /**
   * `terminal`: the provider rejected the grant. `transient`: the provider answered with an
   * error and did not use the token. `ambiguous`: no answer arrived.
   */
  classifyError?(error: unknown): ErrorClass;
}

export interface Hosts {
  /** The OAuth client for this connection. `clientId` is null when a first connect chooses one. */
  client(key: ConnectionKey, clientId: string | null, purpose: string): MaybePromise<OAuthClient>;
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
  | "contention";

/** Carries a code and ids only. Never a token, and never a provider error as `cause`. */
export class ConnectionError extends Error {
  constructor(readonly code: ConnectionErrorCode, detail?: string) {
    super(detail ? `${code}: ${detail}` : code);
    this.name = "ConnectionError";
  }
}

/** A token endpoint answered with an error. */
export class OAuthTokenError extends Error {
  constructor(readonly status: number, readonly oauthError: string | null) {
    super(`token endpoint returned ${status}${oauthError ? ` ${oauthError}` : ""}`);
    this.name = "OAuthTokenError";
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
}

export interface Health {
  status: "disconnected" | "needs_reconnect" | "limited" | "unverified" | "healthy";
  action: "none" | "reconnect" | "wait";
  reason: string | null;
  since: number | null;
  lastProofAt: number | null;
  /** This module does not revoke grants at the provider. */
  providerGrant: "active" | "not_revoked" | "unknown";
}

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

function keyText(key: ConnectionKey): string {
  const subject: Subject = key.subject.kind === "user" ? { kind: "user", userId: key.subject.userId } : { kind: "tenant" };
  return Buffer.from(
    canonicalJsonV2({ tenantId: key.tenantId, connectionId: key.connectionId, provider: key.provider, subject }),
  ).toString("utf8");
}

export function sameKey(a: ConnectionKey, b: ConnectionKey): boolean {
  return keyText(a) === keyText(b);
}

function normalizeScopes(scopes: readonly string[] | undefined): string[] | null {
  if (scopes === undefined) return null;
  return [...new Set(scopes.filter(Boolean))].sort();
}

function emptyDoc(key: ConnectionKey): ConnectionDoc {
  return { v: 1, key, retiredAt: null, record: null, credentials: {}, connects: {}, refresh: null, unanswered: null, generation: 0 };
}

/** Drops connect attempts past their signed deadline, with any credential only they hold. */
function pruneConnects(doc: ConnectionDoc, now: number): void {
  for (const [nonce, attempt] of Object.entries(doc.connects)) {
    if (attempt.exp >= now) continue;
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
    key,
    state: doc.retiredAt !== null ? "revoked" : record?.state ?? "needs_reconnect",
    reason: doc.retiredAt !== null ? "disconnected" : record?.reason ?? null,
    accountId: record?.accountId ?? null,
    clientId: record?.clientId ?? null,
    grantRevision: record?.grantRevision ?? null,
    grantedScopes: record?.grantedScopes ?? null,
    accessExpiresAt: credential?.expiresAt ?? null,
    proof: record ? { result: record.proof.result, at: record.proof.at, current: record.proof.credentialId === record.credentialId } : null,
    proofFailedAt: record?.proofFailedAt ?? null,
    stateSince: doc.retiredAt ?? record?.stateSince ?? null,
  };
}

/** A pure summary for a screen. Codes only. */
export function connectionHealth(
  connection: ConnectionView,
  now: number,
  options: { proofMaxAgeMs?: number; requiredScopes?: readonly string[] } = {},
): Health {
  const base = { reason: connection.reason, since: connection.stateSince, lastProofAt: connection.proof?.at ?? null };
  if (connection.state === "revoked") return { ...base, status: "disconnected", action: "none", providerGrant: "not_revoked" };
  if (connection.state === "needs_reconnect" || connection.proof?.result === "mismatch") {
    return { ...base, status: "needs_reconnect", action: "reconnect", providerGrant: "unknown" };
  }
  const granted = connection.grantedScopes;
  const missing = granted === null ? [] : (options.requiredScopes ?? []).filter((scope) => !granted.includes(scope));
  if (missing.length > 0) {
    return { ...base, status: "limited", action: "reconnect", reason: "scope_missing", providerGrant: "active" };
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
    signal,
  });
  let body: Record<string, unknown> = {};
  try {
    const parsed: unknown = await response.json();
    if (parsed && typeof parsed === "object") body = parsed as Record<string, unknown>;
  } catch {
    // A body that is not JSON carries no OAuth error code.
  }
  if (!response.ok) throw new OAuthTokenError(response.status, typeof body.error === "string" ? body.error : null);
  if (typeof body.access_token !== "string" || body.access_token === "") throw new OAuthTokenError(response.status, "invalid_response");
  return {
    accessToken: body.access_token,
    ...(typeof body.refresh_token === "string" ? { refreshToken: body.refresh_token } : {}),
    ...(typeof body.expires_in === "number" ? { expiresInSeconds: body.expires_in } : {}),
    ...(typeof body.scope === "string" ? { grantedScopes: body.scope.split(/[ ,]+/).filter(Boolean) } : {}),
  };
}

function defaultClassify(error: unknown): ErrorClass {
  if (error instanceof OAuthTokenError) {
    return (error.status === 400 || error.status === 401) && error.oauthError === "invalid_grant" ? "terminal" : "transient";
  }
  return "ambiguous";
}

export interface ConnectionHandle {
  readonly key: ConnectionKey;
  load(): Promise<ConnectionView | null>;
  health(options?: { proofMaxAgeMs?: number }): Promise<Health | null>;
  beginConnect(input: { actorId: string; redirectUri: string; purpose?: string; cookiePath?: string }): Promise<{
    authorizeUrl: string;
    cookie: { value: string; attributes: CookieAttributes };
  }>;
  /** A usable access token for the grant and account the caller was admitted for. */
  accessToken(expect: { grantRevision: string; accountId: string }): Promise<AccessToken>;
  /** Asks the provider which account the current token belongs to and records the answer. */
  verify(): Promise<"proved" | "inactive" | "mismatch" | "unavailable" | "stale">;
  /** Deletes every stored credential of the connection and bars further use. Idempotent. */
  disconnect(): Promise<"retired" | "already_retired">;
}

export interface Connections {
  forTenant(tenantId: string, subject?: Subject): { connection(provider: string, connectionId: string): ConnectionHandle };
  completeConnect(input: {
    state: string;
    cookieValue: string | undefined;
    code: string;
    /** Read by the application from its own session. */
    session: { tenantId: string; subject: Subject; actorId: string };
    /** The application rechecks the actor's permission now. */
    authorize: (verified: VerifiedState) => MaybePromise<boolean>;
  }): Promise<CompleteConnectResult>;
}

type Mutation<T> = { result: T; write?: ConnectionDoc; bind?: { accountId: string } };

export function createConnections(options: ConnectionsOptions): Connections {
  const now = options.now ?? (() => Date.now());
  const sleep = options.sleep ?? ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)));
  const fetchImpl = options.fetch ?? fetch;
  const lifetimeMs = options.stateLifetimeMs ?? 10 * 60_000;
  const leaseMs = options.refreshLeaseMs ?? 60_000;
  const pollMs = options.refreshPollMs ?? 250;
  const skewMs = options.expirySkewMs ?? 5 * 60_000;
  const unknownExpiryMs = options.unknownExpiryRefreshMs ?? 30 * 60_000;

  const strategies = new Map<string, ProviderStrategy>();
  for (const strategy of options.strategies) {
    for (const name of Object.keys(strategy.oauth.extraAuthorizeParams ?? {})) {
      if (RESERVED_AUTHORIZE_PARAMS.has(name)) throw new ConnectionError("invalid_strategy", `${strategy.provider} sets reserved parameter ${name}`);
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

  async function read(key: ConnectionKey): Promise<{ doc: ConnectionDoc; version: string } | null> {
    const stored = await options.store.read(key);
    if (stored && !sameKey(stored.doc.key, key)) throw new ConnectionError("tenant_boundary", key.connectionId);
    return stored;
  }

  /** Read, decide, conditionally write; repeated until the write is not a conflict. */
  async function mutate<T>(key: ConnectionKey, decide: (doc: ConnectionDoc | null, at: number) => Mutation<T>): Promise<T | WriteRefusal> {
    for (let attempt = 0; attempt < MAX_WRITE_ATTEMPTS; attempt += 1) {
      const stored = await read(key);
      const decision = decide(stored ? structuredClone(stored.doc) : null, now());
      if (!decision.write) return decision.result;
      const outcome = await options.store.write(key, decision.write, stored?.version ?? null, decision.bind ? { bind: decision.bind } : undefined);
      if (outcome === "written") return decision.result;
      if (outcome !== "conflict") return new WriteRefusal(outcome);
    }
    throw new ConnectionError("contention", key.connectionId);
  }

  class WriteRefusal {
    constructor(readonly reason: "account_claimed" | "not_permitted") {}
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
  ): Promise<SealedCredential> {
    const at = now();
    const refresh = tokens.refreshToken === undefined ? previousRefresh : tokens.refreshToken;
    return {
      ...ids,
      accessToken: await sealer().seal(tokens.accessToken, binding(key, ids, "access_token")),
      refreshToken: refresh === null ? null : await sealer().seal(refresh, binding(key, ids, "refresh_token")),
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
    input: { actorId: string; redirectUri: string; purpose?: string; cookiePath?: string },
  ): Promise<{ authorizeUrl: string; cookie: { value: string; attributes: CookieAttributes } }> {
    const strategy = strategyFor(key.provider);
    const purpose = input.purpose ?? "connect";
    const stored = await read(key);
    if (stored?.doc.retiredAt != null) throw new ConnectionError("revoked", key.connectionId);
    const record = stored?.doc.record ?? null;
    const client = await options.hosts.client(key, record?.clientId ?? null, purpose);
    const nonce = randomBytes(32).toString("base64url");
    const verifier = randomBytes(32).toString("base64url");
    const iat = now();
    const payload: StatePayload = {
      v: 2,
      key: JSON.parse(keyText(key)) as ConnectionKey,
      actor: input.actorId,
      purpose,
      target: record ? { grantRevision: record.grantRevision, accountId: record.accountId } : null,
      clientId: client.clientId,
      scopes: [...strategy.oauth.scopes],
      redirectUri: input.redirectUri,
      nonce,
      iat,
      exp: iat + lifetimeMs,
    };
    const encoded = Buffer.from(canonicalJsonV2(payload)).toString("base64url");
    const state = `${encoded}.${(await stateMac(encoded)).toString("base64url")}`;
    const url = new URL(strategy.oauth.authorizeUrl);
    for (const [name, value] of Object.entries(strategy.oauth.extraAuthorizeParams ?? {})) url.searchParams.set(name, value);
    url.searchParams.set("response_type", "code");
    url.searchParams.set("client_id", client.clientId);
    url.searchParams.set("redirect_uri", input.redirectUri);
    url.searchParams.set("scope", strategy.oauth.scopes.join(" "));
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
          path: input.cookiePath ?? new URL(input.redirectUri).pathname,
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

  async function completeConnect(input: Parameters<Connections["completeConnect"]>[0]): Promise<CompleteConnectResult> {
    const reject = (reason: ConnectRejection): CompleteConnectResult => ({ status: "rejected", reason });
    const payload = await readState(input.state);
    if (!payload) return reject("bad_state");
    if (payload.iat > now() + FUTURE_SKEW_MS || now() > payload.exp) return reject("expired");
    const [cookieNonce = "", verifier = ""] = (input.cookieValue ?? "").split(".");
    const a = Buffer.from(cookieNonce);
    const b = Buffer.from(payload.nonce);
    if (!verifier || a.length !== b.length || !timingSafeEqual(a, b)) return reject("bad_nonce");
    const key = payload.key;
    const sessionKey: ConnectionKey = { ...key, tenantId: input.session.tenantId, subject: input.session.subject };
    if (!sameKey(sessionKey, key) || input.session.actorId !== payload.actor) return reject("session_mismatch");
    const strategy = strategyFor(key.provider);
    if (!(await input.authorize({ key, actorId: payload.actor, purpose: payload.purpose, reconnect: payload.target !== null }))) {
      return reject("not_authorized");
    }
    const nonce = payload.nonce;
    const targetHolds = (doc: ConnectionDoc | null): boolean =>
      payload.target === null
        ? !doc?.record
        : doc?.record?.grantRevision === payload.target.grantRevision && doc.record.accountId === payload.target.accountId;

    const claimed = await mutate<ConnectRejection | "claimed">(key, (stored, at) => {
      const doc = stored ?? emptyDoc(key);
      if (doc.retiredAt !== null) return { result: "retired" };
      pruneConnects(doc, at);
      if (doc.connects[nonce]) return { result: "replayed" };
      if (at > payload.exp) return { result: "too_late" };
      if (!targetHolds(doc)) return { result: "target_changed" };
      doc.connects[nonce] = { exp: payload.exp, phase: "open", credentialId: null };
      return { result: "claimed", write: doc };
    });
    if (claimed !== "claimed") return reject(claimed instanceof WriteRefusal ? claimed.reason : claimed);

    const abandon = async (): Promise<void> => {
      await mutate<null>(key, (doc) => {
        if (!doc || doc.connects[nonce]?.phase !== "open") return { result: null };
        closeConnect(doc, nonce);
        return { result: null, write: doc };
      });
    };

    const client = await options.hosts.client(key, payload.clientId, payload.purpose);
    let tokens: TokenResponse;
    try {
      const signal = AbortSignal.timeout(leaseMs);
      tokens = strategy.exchangeCode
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
          );
    } catch {
      await abandon();
      return reject("retry_connect");
    }
    const ids = { credentialId: randomUUID(), grantRevision: randomUUID() };
    const credential = await sealTokens(key, ids, tokens, null);
    const saved = await mutate<boolean>(key, (doc) => {
      if (!doc || doc.retiredAt !== null || doc.connects[nonce]?.phase !== "open") return { result: false };
      doc.credentials[ids.credentialId] = credential;
      doc.connects[nonce] = { exp: payload.exp, phase: "open", credentialId: ids.credentialId };
      return { result: true, write: doc };
    });
    if (saved !== true) return reject("retired");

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
        doc.generation += 1;
        doc.record = {
          state: "live",
          reason: null,
          accountId,
          clientId: client.clientId,
          grantRevision: ids.grantRevision,
          credentialId: ids.credentialId,
          grantedScopes: scopes,
          proof: { result: "proved", at, credentialId: ids.credentialId },
          proofFailedAt: null,
          stateSince: at,
        };
        doc.connects[nonce] = { exp: payload.exp, phase: "closed", credentialId: null };
        return { result: "committed", write: doc, bind: { accountId } };
      },
    );
    if (committed !== "committed") {
      await abandon();
      return reject(committed instanceof WriteRefusal ? committed.reason : committed);
    }
    return { status: "connected", key, accountId, grantRevision: ids.grantRevision };
  }

  /** The record and its credential, or the error that says why no token can be returned. */
  function admitted(key: ConnectionKey, doc: ConnectionDoc | null, expect?: { grantRevision: string; accountId: string }) {
    if (!doc) throw new ConnectionError("not_connected", key.connectionId);
    if (doc.retiredAt !== null) throw new ConnectionError("revoked", key.connectionId);
    const record = doc.record;
    if (!record) throw new ConnectionError("not_connected", key.connectionId);
    if (expect && (record.grantRevision !== expect.grantRevision || record.accountId !== expect.accountId)) {
      throw new ConnectionError("grant_changed", key.connectionId);
    }
    if (record.state !== "live") throw new ConnectionError("needs_reconnect", record.reason ?? undefined);
    const credential = record.credentialId ? doc.credentials[record.credentialId] : undefined;
    if (!credential) throw new ConnectionError("not_connected", key.connectionId);
    return { record, credential };
  }

  const isCurrent = (doc: ConnectionDoc | null, credentialId: string): doc is ConnectionDoc =>
    Boolean(doc && doc.retiredAt === null && doc.record?.state === "live" && doc.record.credentialId === credentialId);

  /** Records a definite or missing answer about the credential the row points at. */
  async function proveCurrent(key: ConnectionKey, strategy: ProviderStrategy, credential: SealedCredential, accountId: string, clientId: string, canRefresh: boolean) {
    const client = await options.hosts.client(key, clientId, "token");
    const token = await sealer().open(credential.accessToken, binding(key, credential, "access_token"));
    const identity = await identify(strategy, client, token);
    const outcome: "proved" | "inactive" | "mismatch" | "unavailable" =
      identity === "unavailable" ? "unavailable" : !identity.active ? "inactive" : identity.accountId === accountId ? "proved" : "mismatch";
    const written = await mutate<boolean>(key, (doc, at) => {
      if (!isCurrent(doc, credential.credentialId)) return { result: false };
      const record = doc.record!;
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

  async function accessToken(key: ConnectionKey, expect: { grantRevision: string; accountId: string }): Promise<AccessToken> {
    const strategy = strategyFor(key.provider);
    const kind = strategy.oauth.refreshTokens;
    const maxUnanswered = typeof kind === "object" ? kind.rotating.maxUnanswered : Number.POSITIVE_INFINITY;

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
      const openCurrent = async (): Promise<AccessToken> => ({
        accessToken: await sealer().open(credential.accessToken, binding(key, credential, "access_token")),
        expiresAt: credential.expiresAt,
        credentialId: credential.credentialId,
      });
      /** The current token if it may still be returned, else the provider is unavailable. */
      const fallback = async (): Promise<AccessToken> => {
        if (proved && !expired) return openCurrent();
        throw new ConnectionError("provider_unavailable", key.provider);
      };
      if (!due) return openCurrent();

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
        if (proved) return openCurrent();
        const proof = await proveCurrent(key, strategy, credential, record.accountId, record.clientId, false);
        if (proof.outcome === "proved") return { accessToken: proof.token, expiresAt: credential.expiresAt, credentialId: credential.credentialId };
        if (proof.outcome === "unavailable") throw new ConnectionError("provider_unavailable", key.provider);
        continue;
      }

      type Begin =
        | { status: "owner"; generation: number }
        | { status: "resume"; generation: number; candidate: SealedCredential }
        | { status: "busy"; until: number }
        | { status: "stale" };
      const begin = await mutate<Begin>(key, (doc, t) => {
        if (!isCurrent(doc, credential.credentialId)) return { result: { status: "stale" } };
        const open = doc.refresh;
        if (open?.phase === "saved" && open.credentialId && doc.credentials[open.credentialId]) {
          return { result: { status: "resume", generation: open.generation, candidate: doc.credentials[open.credentialId]! } };
        }
        if (open && t < open.expiresAt) return { result: { status: "busy", until: open.expiresAt } };
        const unanswered = doc.unanswered?.credentialId === credential.credentialId ? doc.unanswered.count : 0;
        if (unanswered >= maxUnanswered) {
          doc.refresh = null;
          needsReconnect(doc, "refresh_unanswered", t);
          return { result: { status: "stale" }, write: doc };
        }
        doc.generation += 1;
        doc.refresh = { generation: doc.generation, phase: "claimed", sourceCredentialId: credential.credentialId, credentialId: null, expiresAt: t + leaseMs };
        return { result: { status: "owner", generation: doc.generation }, write: doc };
      });
      if (begin instanceof WriteRefusal || begin.status === "stale") continue;
      if (begin.status === "busy") {
        // Look again soon: the owner usually finishes long before its lease ends.
        await sleep(Math.max(1, Math.min(pollMs, begin.until - now())));
        continue;
      }
      const generation = begin.generation;
      const owns = (doc: ConnectionDoc | null, phase: RefreshAttempt["phase"]): doc is ConnectionDoc =>
        isCurrent(doc, credential.credentialId) && doc.refresh?.generation === generation && doc.refresh.phase === phase;
      const client = await options.hosts.client(key, record.clientId, "token");

      let candidate: SealedCredential;
      let candidateToken: string;
      if (begin.status === "resume") {
        candidate = begin.candidate;
        candidateToken = await sealer().open(candidate.accessToken, binding(key, candidate, "access_token"));
      } else {
        const refreshToken = await sealer().open(credential.refreshToken!, binding(key, credential, "refresh_token"));
        // The submission is counted, durably, before it is made. A worker that lost its lease does not send.
        const sent = await mutate<boolean>(key, (doc, t) => {
          if (!owns(doc, "claimed") || t >= doc.refresh!.expiresAt) return { result: false };
          doc.refresh!.phase = "sent";
          const prior = doc.unanswered?.credentialId === credential.credentialId ? doc.unanswered.count : 0;
          doc.unanswered = { credentialId: credential.credentialId, count: prior + 1 };
          return { result: true, write: doc };
        });
        if (sent !== true) continue;

        let tokens: TokenResponse;
        try {
          const signal = AbortSignal.timeout(Math.floor(leaseMs * 0.8));
          tokens = strategy.refresh
            ? await strategy.refresh({ refreshToken, client, fetch: fetchImpl, signal })
            : await tokenRequest(
                fetchImpl,
                strategy.oauth.tokenUrl,
                { grant_type: "refresh_token", refresh_token: refreshToken, client_id: client.clientId, client_secret: client.clientSecret },
                signal,
              );
        } catch (error) {
          const errorClass = (strategy.classifyError ?? defaultClassify)(error);
          // One conditional write settles the attempt: its end, the count, and any state change.
          const settled = await mutate<boolean>(key, (doc, t) => {
            if (!owns(doc, "sent")) return { result: false };
            doc.refresh = null;
            if (errorClass === "transient" && doc.unanswered) {
              doc.unanswered = doc.unanswered.count > 1 ? { credentialId: credential.credentialId, count: doc.unanswered.count - 1 } : null;
            }
            if (errorClass === "terminal") needsReconnect(doc, "refresh_rejected", t);
            return { result: true, write: doc };
          });
          if (settled !== true || errorClass === "terminal") continue;
          return fallback();
        }
        const ids = { credentialId: randomUUID(), grantRevision: credential.grantRevision };
        candidate = await sealTokens(key, ids, tokens, refreshToken);
        candidateToken = tokens.accessToken;
        const saved = await mutate<boolean>(key, (doc) => {
          if (!owns(doc, "sent")) return { result: false };
          doc.credentials[candidate.credentialId] = candidate;
          doc.refresh = { ...doc.refresh!, phase: "saved", credentialId: candidate.credentialId };
          return { result: true, write: doc };
        });
        if (saved !== true) continue;
      }

      const identity = await identify(strategy, client, candidateToken);
      const ownsSaved = (doc: ConnectionDoc | null): doc is ConnectionDoc => owns(doc, "saved") && doc.refresh!.credentialId === candidate.credentialId;
      if (identity === "unavailable") {
        await mutate<null>(key, (doc, t) => {
          if (!ownsSaved(doc)) return { result: null };
          doc.record!.proofFailedAt = t;
          return { result: null, write: doc };
        });
        return fallback();
      }
      const definite: ProofResult = !identity.active ? "inactive" : identity.accountId === record.accountId ? "proved" : "mismatch";
      const published = await mutate<boolean>(key, (doc, t) => {
        if (!ownsSaved(doc)) return { result: false };
        const row = doc.record!;
        doc.refresh = null;
        if (definite !== "proved") {
          delete doc.credentials[candidate.credentialId];
          row.proof = { result: definite, at: t, credentialId: credential.credentialId };
          needsReconnect(doc, definite === "mismatch" ? "account_mismatch" : "refreshed_token_inactive", t);
          return { result: false, write: doc };
        }
        delete doc.credentials[credential.credentialId];
        doc.unanswered = null;
        row.credentialId = candidate.credentialId;
        row.proof = { result: "proved", at: t, credentialId: candidate.credentialId };
        row.proofFailedAt = null;
        const scopes = normalizeScopes(identity.grantedScopes) ?? candidate.scopes;
        if (scopes) row.grantedScopes = scopes;
        return { result: true, write: doc };
      });
      if (published === true) return { accessToken: candidateToken, expiresAt: candidate.expiresAt, credentialId: candidate.credentialId };
    }
    throw new ConnectionError("contention", key.connectionId);
  }

  async function verify(key: ConnectionKey): Promise<"proved" | "inactive" | "mismatch" | "unavailable" | "stale"> {
    const strategy = strategyFor(key.provider);
    const stored = await read(key);
    const { record, credential } = admitted(key, stored?.doc ?? null);
    const canRefresh = strategy.oauth.refreshTokens !== "none" && credential.refreshToken !== null;
    return (await proveCurrent(key, strategy, credential, record.accountId, record.clientId, canRefresh)).outcome;
  }

  async function disconnect(key: ConnectionKey): Promise<"retired" | "already_retired"> {
    const result = await mutate<"retired" | "already_retired">(key, (stored, at) => {
      const doc = stored ?? emptyDoc(key);
      if (doc.retiredAt !== null) return { result: "already_retired" };
      doc.retiredAt = at;
      doc.credentials = {};
      doc.refresh = null;
      doc.unanswered = null;
      if (doc.record) doc.record.credentialId = null;
      for (const nonce of Object.keys(doc.connects)) doc.connects[nonce] = { exp: doc.connects[nonce]!.exp, phase: "closed", credentialId: null };
      return { result: "retired", write: doc };
    });
    if (result instanceof WriteRefusal) throw new ConnectionError("contention", key.connectionId);
    return result;
  }

  return {
    forTenant(tenantId, subject = { kind: "tenant" }) {
      return {
        connection(provider, connectionId): ConnectionHandle {
          const key: ConnectionKey = { tenantId, connectionId, provider, subject };
          const load = async (): Promise<ConnectionView | null> => {
            const stored = await read(key);
            return stored ? view(key, stored.doc) : null;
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
          };
        },
      };
    },
    completeConnect,
  };
}
