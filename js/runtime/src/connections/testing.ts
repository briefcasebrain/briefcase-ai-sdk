import { randomUUID } from "node:crypto";

import { canonicalJsonV2 } from "../integrity/index.js";
import {
  OAuthTokenError,
  sameKey,
  type ConnectionDoc,
  type ConnectionKey,
  type ConnectionStore,
  type ErrorClass,
  type Identity,
  type ProviderStrategy,
  type TokenResponse,
  type WriteResult,
} from "./index.js";

const text = (key: ConnectionKey): string => Buffer.from(canonicalJsonV2(key as unknown as Record<string, unknown>)).toString("utf8");

export interface MemoryStore extends ConnectionStore {
  /** Every stored document, by canonical key text. A deep copy. */
  dump(): Record<string, ConnectionDoc>;
  /** Replaces a stored document without a version check, as a database administrator could. */
  tamper(key: ConnectionKey, change: (doc: ConnectionDoc) => void): void;
}

/**
 * An in-memory reference store. Its binding rule: one provider account belongs to at most one
 * connection that is not retired, across all tenants.
 */
export function createMemoryStore(): MemoryStore {
  const rows = new Map<string, { doc: ConnectionDoc; version: number }>();
  return {
    async read(key) {
      const row = rows.get(text(key));
      return row ? { doc: structuredClone(row.doc), version: String(row.version) } : null;
    },
    async write(key, doc, expectedVersion, options): Promise<WriteResult> {
      const id = text(key);
      const row = rows.get(id);
      if ((row ? String(row.version) : null) !== expectedVersion) return "conflict";
      if (options?.bind) {
        for (const [otherId, other] of rows) {
          if (otherId === id || other.doc.retiredAt !== null || other.doc.key.provider !== key.provider) continue;
          if (other.doc.record?.accountId === options.bind.accountId) return "account_claimed";
        }
      }
      rows.set(id, { doc: structuredClone(doc), version: (row?.version ?? 0) + 1 });
      return "written";
    },
    dump() {
      return Object.fromEntries([...rows].map(([id, row]) => [id, structuredClone(row.doc)]));
    },
    tamper(key, change) {
      const row = rows.get(text(key));
      if (row) change(row.doc);
    },
  };
}

type RefreshScript = "ok" | "terminal" | "transient" | "lost" | "drop";
type IdentifyScript = "ok" | "unavailable" | "inactive" | { accountId: string; active?: boolean };

export interface FakeProvider {
  strategy: ProviderStrategy;
  /** Registers an authorization code that will exchange into tokens for `accountId`. */
  code(accountId: string, options?: { expiresInSeconds?: number | null; scopes?: string[]; refreshToken?: boolean }): string;
  calls: { exchange: number; refresh: number; identify: number };
  /** Outcomes for the next refresh calls, in order; `ok` once the list is empty. */
  refreshScript: RefreshScript[];
  /** Outcomes for the next identify calls, in order; `ok` once the list is empty. */
  identifyScript: IdentifyScript[];
  /** Makes the next refresh call wait, after the provider has processed it, until the returned function is called. */
  holdRefreshResponses(): () => void;
  /** Makes the next identify call wait until the returned function is called. */
  holdIdentify(): () => void;
  /** Every token the provider has issued, for checking that none leaks into errors. */
  issued: string[];
}

/**
 * A provider that issues, rotates and identifies tokens in memory and counts every call.
 * `lost`: the provider rotates the refresh token and the response never arrives.
 * `drop`: the request never reaches the provider.
 */
export function createFakeProvider(options: {
  provider?: string;
  refreshTokens?: ProviderStrategy["oauth"]["refreshTokens"];
  expiresInSeconds?: number | null;
  classifyError?: (error: unknown) => ErrorClass;
} = {}): FakeProvider {
  const refreshTokens = options.refreshTokens ?? { rotating: { maxUnanswered: 2 } };
  const rotating = typeof refreshTokens === "object";
  const codes = new Map<string, { accountId: string; expiresInSeconds: number | null; scopes: string[] | undefined; refreshToken: boolean }>();
  const access = new Map<string, string>();
  const refresh = new Map<string, { accountId: string; scopes: string[] | undefined }>();
  let hold: Promise<void> | null = null;
  let identifyHold: Promise<void> | null = null;
  const holder = (set: (promise: Promise<void> | null) => void) => (): (() => void) => {
    let release!: () => void;
    set(new Promise<void>((resolve) => {
      release = resolve;
    }));
    return release;
  };
  const fake: FakeProvider = {
    calls: { exchange: 0, refresh: 0, identify: 0 },
    refreshScript: [],
    identifyScript: [],
    issued: [],
    code(accountId, codeOptions = {}) {
      const code = `code-${randomUUID()}`;
      codes.set(code, {
        accountId,
        expiresInSeconds: codeOptions.expiresInSeconds === undefined ? options.expiresInSeconds ?? 3600 : codeOptions.expiresInSeconds,
        scopes: codeOptions.scopes,
        refreshToken: codeOptions.refreshToken ?? refreshTokens !== "none",
      });
      return code;
    },
    holdRefreshResponses: holder((promise) => {
      hold = promise;
    }),
    holdIdentify: holder((promise) => {
      identifyHold = promise;
    }),
    strategy: {
      provider: options.provider ?? "fake",
      oauth: { authorizeUrl: "https://provider.test/authorize", tokenUrl: "https://provider.test/token", scopes: ["read"], refreshTokens },
      ...(options.classifyError ? { classifyError: options.classifyError } : {}),
      async exchangeCode({ code }): Promise<TokenResponse> {
        fake.calls.exchange += 1;
        const grant = codes.get(code);
        if (!grant) throw new OAuthTokenError(400, "invalid_grant");
        codes.delete(code);
        return issue(grant.accountId, grant.expiresInSeconds, grant.scopes, grant.refreshToken);
      },
      async refresh({ refreshToken }): Promise<TokenResponse> {
        fake.calls.refresh += 1;
        const script = fake.refreshScript.shift() ?? "ok";
        if (script === "drop") throw new TypeError("fetch failed");
        if (script === "transient") throw new OAuthTokenError(503, null);
        const grant = refresh.get(refreshToken);
        if (script === "terminal" || !grant) throw new OAuthTokenError(400, "invalid_grant");
        if (rotating) refresh.delete(refreshToken);
        const tokens = issue(grant.accountId, options.expiresInSeconds ?? 3600, grant.scopes, rotating);
        const waiting = hold;
        hold = null;
        if (waiting) await waiting;
        if (script === "lost") throw new TypeError("fetch failed");
        return tokens;
      },
      async identify({ accessToken }): Promise<Identity> {
        fake.calls.identify += 1;
        const script = fake.identifyScript.shift() ?? "ok";
        const waiting = identifyHold;
        identifyHold = null;
        if (waiting) await waiting;
        if (script === "unavailable") throw new TypeError("fetch failed");
        if (script === "inactive") return { active: false, accountId: null };
        if (typeof script === "object") return { active: script.active ?? true, accountId: script.accountId };
        const accountId = access.get(accessToken);
        return accountId ? { active: true, accountId } : { active: false, accountId: null };
      },
    },
  };
  function issue(accountId: string, expiresInSeconds: number | null, scopes: string[] | undefined, withRefresh: boolean): TokenResponse {
    const accessToken = `at-${randomUUID()}`;
    access.set(accessToken, accountId);
    fake.issued.push(accessToken);
    const response: TokenResponse = { accessToken, expiresInSeconds, ...(scopes ? { grantedScopes: scopes } : {}) };
    if (withRefresh) {
      const token = `rt-${randomUUID()}`;
      refresh.set(token, { accountId, scopes });
      fake.issued.push(token);
      response.refreshToken = token;
    }
    return response;
  }
  return fake;
}

export interface ConformanceCase {
  name: string;
  run(): Promise<void>;
}

function check(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(`store conformance: ${message}`);
}

function sampleDoc(key: ConnectionKey, marker: string): ConnectionDoc {
  return {
    v: 1,
    key,
    retiredAt: null,
    record: {
      state: "live",
      reason: null,
      accountId: `account-${marker}`,
      clientId: "client",
      grantRevision: `grant-${marker}`,
      credentialId: `credential-${marker}`,
      grantedScopes: null,
      proof: { result: "proved", at: 1, credentialId: `credential-${marker}` },
      proofFailedAt: null,
      stateSince: 1,
    },
    credentials: {
      [`credential-${marker}`]: {
        credentialId: `credential-${marker}`,
        grantRevision: `grant-${marker}`,
        accessToken: `sealed-access-${marker}`,
        refreshToken: `sealed-refresh-${marker}`,
        expiresAt: null,
        savedAt: 1,
        scopes: null,
      },
    },
    connects: {},
    refresh: null,
    unanswered: null,
    generation: 0,
  };
}

/**
 * Contract tests for a `ConnectionStore`. `makeStore` returns a fresh, empty store. The keys
 * used collide across tenants on connection id and provider, and across subjects within a
 * tenant, so a store that drops any part of the key from its predicate fails.
 */
export function storeConformance(makeStore: () => Promise<ConnectionStore> | ConnectionStore): ConformanceCase[] {
  const a: ConnectionKey = { tenantId: "tenant-a", connectionId: "shared-id", provider: "shared", subject: { kind: "tenant" } };
  const b: ConnectionKey = { ...a, tenantId: "tenant-b" };
  const aUser: ConnectionKey = { ...a, subject: { kind: "user", userId: "user-1" } };
  const aOtherProvider: ConnectionKey = { ...a, provider: "other" };
  const neighbours = [b, aUser, aOtherProvider];

  return [
    {
      name: "reads nothing for a key that was never written",
      async run() {
        const store = await makeStore();
        check((await store.read(a)) === null, "an unwritten key returned a document");
      },
    },
    {
      name: "creates only when nothing is stored and updates only at the stored version",
      async run() {
        const store = await makeStore();
        check((await store.write(a, sampleDoc(a, "1"), null)) === "written", "first create was refused");
        check((await store.write(a, sampleDoc(a, "2"), null)) === "conflict", "a second create overwrote the first");
        const first = await store.read(a);
        check(first !== null, "a created document could not be read");
        check((await store.write(a, sampleDoc(a, "3"), first.version)) === "written", "an update at the current version was refused");
        check((await store.write(a, sampleDoc(a, "4"), first.version)) === "conflict", "an update at a stale version was accepted");
        check((await store.read(a))?.doc.record?.accountId === "account-3", "the stored document is not the last accepted write");
      },
    },
    {
      name: "accepts exactly one of 50 concurrent writers at one version",
      async run() {
        const store = await makeStore();
        await store.write(a, sampleDoc(a, "0"), null);
        const base = (await store.read(a))!.version;
        const results = await Promise.all(Array.from({ length: 50 }, (_, i) => store.write(a, sampleDoc(a, `w${i}`), base)));
        check(results.filter((result) => result === "written").length === 1, `${results.filter((result) => result === "written").length} writers won`);
      },
    },
    {
      name: "keeps tenants, subjects and providers apart when ids collide",
      async run() {
        const store = await makeStore();
        for (const key of neighbours) await store.write(key, sampleDoc(key, `n-${key.tenantId}-${key.provider}-${key.subject.kind}`), null);
        const before = await Promise.all(neighbours.map((key) => store.read(key)));
        check((await store.read(a)) === null, "a read returned a neighbour's document");
        await store.write(a, sampleDoc(a, "mine"), null);
        const mine = await store.read(a);
        check(mine !== null && sameKey(mine.doc.key, a), "a read returned a document for another key");
        check(mine.doc.record?.accountId === "account-mine", "a read returned another key's data");
        await store.write(a, sampleDoc(a, "mine-2"), mine.version);
        await store.write(a, sampleDoc(a, "mine-3"), "not-a-version");
        const after = await Promise.all(neighbours.map((key) => store.read(key)));
        check(JSON.stringify(after) === JSON.stringify(before), "a write for one key changed a neighbour");
      },
    },
    {
      name: "returns copies: changing a read document does not change the store",
      async run() {
        const store = await makeStore();
        await store.write(a, sampleDoc(a, "1"), null);
        const first = (await store.read(a))!;
        first.doc.credentials = {};
        check(Object.keys((await store.read(a))!.doc.credentials).length === 1, "mutating a read result changed stored state");
      },
    },
    {
      name: "a refused bind writes nothing",
      async run() {
        const store = await makeStore();
        await store.write(b, sampleDoc(b, "held"), null, { bind: { accountId: "account-held" } });
        const refused = await store.write(a, sampleDoc(a, "held"), null, { bind: { accountId: "account-held" } });
        if (refused === "written") return; // This store's binding rule allows two tenants one account.
        check(refused === "account_claimed" || refused === "not_permitted", `unexpected bind result ${refused}`);
        check((await store.read(a)) === null, "a refused bind still wrote the document");
      },
    },
  ];
}

export interface FakeOAuthServer {
  /** Pass as `fetch`. Serves `POST <origin>/token` (RFC 6749) and `GET <origin>/userinfo` (`{ sub, active }`). */
  fetch: typeof fetch;
  origin: string;
  code(accountId: string): string;
  calls: { token: number; userinfo: number };
  /** Status codes for the next token calls, in order; 200 once the list is empty. */
  tokenStatus: number[];
  issued: string[];
}

/** An RFC 6749 token endpoint and an identity endpoint, in memory, behind a `fetch` function. */
export function createFakeOAuthServer(options: { origin?: string; rotate?: boolean; client?: { clientId: string; clientSecret: string } } = {}): FakeOAuthServer {
  const origin = options.origin ?? "https://oauth.test";
  const client = options.client ?? { clientId: "client-1", clientSecret: "client-secret" };
  const codes = new Map<string, string>();
  const access = new Map<string, string>();
  const refresh = new Map<string, string>();
  const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
  const server: FakeOAuthServer = {
    origin,
    calls: { token: 0, userinfo: 0 },
    tokenStatus: [],
    issued: [],
    code(accountId) {
      const code = `code-${randomUUID()}`;
      codes.set(code, accountId);
      return code;
    },
    fetch: (async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(typeof input === "string" || input instanceof URL ? input : input.url);
      if (url.origin !== origin) throw new TypeError("fetch failed");
      if (url.pathname === "/userinfo") {
        server.calls.userinfo += 1;
        const token = new Headers(init?.headers).get("authorization")?.replace(/^Bearer /, "") ?? "";
        const accountId = access.get(token);
        return accountId ? json(200, { sub: accountId, active: true }) : json(401, { active: false });
      }
      if (url.pathname !== "/token" || init?.method !== "POST") return json(404, {});
      server.calls.token += 1;
      const status = server.tokenStatus.shift() ?? 200;
      if (status !== 200) return json(status, { error: status === 400 ? "invalid_grant" : "temporarily_unavailable" });
      const form = new URLSearchParams(String(init.body));
      if (form.get("client_id") !== client.clientId || form.get("client_secret") !== client.clientSecret) return json(401, { error: "invalid_client" });
      let accountId: string | undefined;
      let keptRefresh: string | undefined;
      if (form.get("grant_type") === "authorization_code") {
        const code = form.get("code") ?? "";
        accountId = codes.get(code);
        codes.delete(code);
        if (!form.get("code_verifier")) return json(400, { error: "invalid_request" });
      } else if (form.get("grant_type") === "refresh_token") {
        const token = form.get("refresh_token") ?? "";
        accountId = refresh.get(token);
        if (options.rotate) refresh.delete(token);
        else keptRefresh = token;
      }
      if (!accountId) return json(400, { error: "invalid_grant" });
      const accessToken = `at-${randomUUID()}`;
      access.set(accessToken, accountId);
      server.issued.push(accessToken);
      const body: Record<string, unknown> = { access_token: accessToken, token_type: "Bearer", expires_in: 3600, scope: form.get("scope") ?? "read" };
      if (!keptRefresh) {
        const refreshToken = `rt-${randomUUID()}`;
        refresh.set(refreshToken, accountId);
        server.issued.push(refreshToken);
        body.refresh_token = refreshToken;
      }
      return json(200, body);
    }) as typeof fetch,
  };
  return server;
}

/**
 * Contract tests for a `ProviderStrategy`, run against a server the caller controls through
 * `server.fetch`. `connect` must complete a connect for `accountId` and return what a token
 * request needs; the cases then drive refresh and failure paths through it.
 */
export function providerConformance(
  strategy: ProviderStrategy,
  setup: () => Promise<{
    server: Pick<FakeOAuthServer, "calls" | "tokenStatus" | "issued">;
    /** Connects `accountId` and returns a function that asks for an access token. */
    connect(accountId: string): Promise<{ accessToken(): Promise<{ accessToken: string }>; advancePastExpiry(): void; state(): Promise<string | undefined> }>;
  }>,
): ConformanceCase[] {
  const fail = (message: string): never => {
    throw new Error(`provider conformance (${strategy.provider}): ${message}`);
  };
  const leaks = (error: unknown, issued: readonly string[]): boolean => {
    const text = `${String(error)} ${JSON.stringify(error)} ${String((error as Error | undefined)?.cause ?? "")}`;
    return issued.some((token) => text.includes(token));
  };
  return [
    {
      name: "connects, proves the account and serves a token",
      async run() {
        const { connect } = await setup();
        const connection = await connect("account-1");
        if (!(await connection.accessToken()).accessToken) fail("no access token after connect");
        if ((await connection.state()) !== "live") fail("connection is not live after connect");
      },
    },
    {
      name: "refreshes near expiry with one token call and proves the new token",
      async run() {
        const { connect, server } = await setup();
        const connection = await connect("account-1");
        const before = (await connection.accessToken()).accessToken;
        const tokenCalls = server.calls.token;
        const identityCalls = server.calls.userinfo;
        connection.advancePastExpiry();
        const after = (await connection.accessToken()).accessToken;
        if (after === before) fail("the token did not change after expiry");
        if (server.calls.token !== tokenCalls + 1) fail(`${server.calls.token - tokenCalls} token calls for one refresh`);
        if (server.calls.userinfo <= identityCalls) fail("the refreshed token was not identified");
      },
    },
    {
      name: "treats a provider error answer as transient and a rejected grant as terminal",
      async run() {
        const { connect, server } = await setup();
        const connection = await connect("account-1");
        connection.advancePastExpiry();
        server.tokenStatus.push(503);
        const transient = await connection.accessToken().then(() => null, (error: unknown) => error);
        if (transient === null) fail("a 503 from the token endpoint returned a token past expiry");
        if (leaks(transient, server.issued)) fail("a token appears in a transient error");
        if ((await connection.state()) !== "live") fail("a 503 changed the connection state");
        server.tokenStatus.push(400);
        const terminal = await connection.accessToken().then(() => null, (error: unknown) => error);
        if (terminal === null) fail("a rejected grant returned a token");
        if (leaks(terminal, server.issued)) fail("a token appears in a terminal error");
        if ((await connection.state()) !== "needs_reconnect") fail("a rejected grant did not move the connection to needs_reconnect");
      },
    },
  ];
}
