import { createHmac, randomUUID, timingSafeEqual } from "node:crypto";

import { canonicalJsonV2 } from "../integrity/index.js";
import {
  OAuthTokenError,
  ConnectionError,
  sameKey,
  type ConnectionDoc,
  type ConnectionKey,
  type ConnectionStore,
  type ErrorClass,
  type Identity,
  type ProviderStrategy,
  type Resource,
  type ResourceSink,
  type TokenResponse,
  type WebhookRequest,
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
export function createMemoryStore(options: { now?: () => number; accountRule?: "exclusive" | "shared" } = {}): MemoryStore {
  const clock = options.now ?? (() => Date.now());
  const rows = new Map<string, { doc: ConnectionDoc; version: number }>();
  return {
    async read(key) {
      const row = rows.get(text(key));
      return row ? { doc: structuredClone(row.doc), version: String(row.version) } : null;
    },
    async write(key, doc, expectedVersion, writeOptions): Promise<WriteResult> {
      const id = text(key);
      const row = rows.get(id);
      if ((row ? String(row.version) : null) !== expectedVersion) return "conflict";
      if (writeOptions?.notAfter !== undefined && clock() > writeOptions.notAfter) return "expired";
      if (writeOptions?.bind && options.accountRule !== "shared") {
        for (const [otherId, other] of rows) {
          if (otherId === id || other.doc.retiredAt !== null || other.doc.key.provider !== key.provider) continue;
          if (other.doc.record?.accountId === writeOptions.bind.accountId) return "account_claimed";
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
  calls: { exchange: number; refresh: number; identify: number; revoke: number; fetch: number };
  /** Outcomes for the next revoke calls, in order; `ok` once the list is empty. */
  revokeScript: ("ok" | "transient" | "terminal" | "drop")[];
  /** Outcomes for the next fetch calls, in order; `ok` once the list is empty. */
  fetchScript: ("ok" | "transient" | "terminal")[];
  /** Adds resources the account holds. Fetch returns those after the cursor, two per page. */
  addResources(accountId: string, resources: readonly (Resource & Record<string, unknown>)[]): void;
  /** Makes the next fetch wait before yielding its second page until the returned function is called. */
  holdSecondPage(): () => void;
  /** Builds a signed webhook request for this provider's `webhook.verify`. */
  signWebhook(input: { secret: string; url: string; deliveryId: string; signedAt: number; events: { accountId: string; hint: string }[] }): WebhookRequest;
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
  /** The tokens each successful revoke call was given. */
  revokedWith: { accessToken: string; refreshToken: string | null }[];
  /** What the provider itself knows about an access token, with no script and no call counted. */
  truth(accessToken: string): Identity;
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
  /** Whether the strategy has a `revoke`. Default false. */
  revoke?: boolean;
  /** Sets `oauth.refreshTokenSameGrant`. */
  refreshTokenSameGrant?: boolean;
  /** Whether fetch returns its own cursor with each page. Default false. */
  ownsCursor?: boolean;
  /** The provider's clock. With it, an access token past its lifetime identifies as inactive. */
  now?: () => number;
} = {}): FakeProvider {
  const refreshTokens = options.refreshTokens ?? { rotating: { maxUnanswered: 2 } };
  const rotating = typeof refreshTokens === "object";
  const codes = new Map<string, { accountId: string; expiresInSeconds: number | null; scopes: string[] | undefined; refreshToken: boolean }>();
  const access = new Map<string, string>();
  const accessExpiry = new Map<string, number>();
  const refresh = new Map<string, { accountId: string; scopes: string[] | undefined }>();
  let hold: Promise<void> | null = null;
  let identifyHold: Promise<void> | null = null;
  let pageHold: Promise<void> | null = null;
  const held = new Map<string, (Resource & Record<string, unknown>)[]>();
  const revoked = new Set<string>();
  const webhookMac = (secret: string, request: { method: string; url: string }, timestamp: string, deliveryId: string, raw: Uint8Array) =>
    createHmac("sha256", secret).update(`${request.method}\n${request.url}\n${timestamp}\n${deliveryId}\n`).update(raw).digest("hex");
  const holder = (set: (promise: Promise<void> | null) => void) => (): (() => void) => {
    let release!: () => void;
    set(new Promise<void>((resolve) => {
      release = resolve;
    }));
    return release;
  };
  const fake: FakeProvider = {
    calls: { exchange: 0, refresh: 0, identify: 0, revoke: 0, fetch: 0 },
    revokeScript: [],
    fetchScript: [],
    addResources(accountId, resources) {
      held.set(accountId, [...(held.get(accountId) ?? []), ...resources]);
    },
    holdSecondPage: holder((promise) => {
      pageHold = promise;
    }),
    signWebhook({ secret, url, deliveryId, signedAt, events }) {
      const raw = new TextEncoder().encode(JSON.stringify({ events }));
      const timestamp = String(signedAt);
      return {
        method: "POST",
        url,
        headers: new Headers({ "x-delivery": deliveryId, "x-timestamp": timestamp, "x-signature": webhookMac(secret, { method: "POST", url }, timestamp, deliveryId, raw) }),
        raw,
      };
    },
    refreshScript: [],
    identifyScript: [],
    issued: [],
    revokedWith: [],
    truth(accessToken) {
      const lapsed = options.now !== undefined && (accessExpiry.get(accessToken) ?? Number.POSITIVE_INFINITY) <= options.now();
      const accountId = revoked.has(accessToken) || lapsed ? undefined : access.get(accessToken);
      return accountId ? { active: true, accountId } : { active: false, accountId: null };
    },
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
      oauth: {
        authorizeUrl: "https://provider.test/authorize",
        tokenUrl: "https://provider.test/token",
        scopes: ["read"],
        refreshTokens,
        ...(options.refreshTokenSameGrant ? { refreshTokenSameGrant: true } : {}),
      },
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
        if (script === "transient") throw new OAuthTokenError(429, null);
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
        const lapsed = options.now !== undefined && (accessExpiry.get(accessToken) ?? Number.POSITIVE_INFINITY) <= options.now();
        const accountId = revoked.has(accessToken) || lapsed ? undefined : access.get(accessToken);
        return accountId ? { active: true, accountId } : { active: false, accountId: null };
      },
      ...(options.revoke
        ? {
            async revoke({ accessToken, refreshToken }: { accessToken: string; refreshToken: string | null }): Promise<void> {
              fake.calls.revoke += 1;
              const script = fake.revokeScript.shift() ?? "ok";
              if (script === "drop") throw new TypeError("fetch failed");
              if (script === "transient") throw new OAuthTokenError(429, null);
              if (script === "terminal") throw new OAuthTokenError(400, "invalid_grant");
              fake.revokedWith.push({ accessToken, refreshToken });
              const accountId = access.get(accessToken);
              for (const [token, owner] of access) if (owner === accountId) revoked.add(token);
              if (refreshToken) refresh.delete(refreshToken);
            },
          }
        : {}),
      async *fetchResources({ accountId, accessToken, cursor }) {
        fake.calls.fetch += 1;
        const script = fake.fetchScript.shift() ?? "ok";
        if (script === "transient") throw new OAuthTokenError(429, null);
        if (script === "terminal") throw new OAuthTokenError(400, "invalid_grant");
        if (revoked.has(accessToken) || access.get(accessToken) !== accountId) throw new OAuthTokenError(401, "invalid_grant");
        const all = held.get(accountId) ?? [];
        const match = options.ownsCursor && cursor !== null ? /^provider-cursor-(\d+)$/.exec(cursor) : null;
        const offset = match ? Number(match[1]) : 0;
        const after = cursor === null ? Number.NEGATIVE_INFINITY : Date.parse(cursor);
        const due = options.ownsCursor ? all.slice(offset) : all.filter((resource) => resource.occurredAt.getTime() > after);
        for (let index = 0; index < due.length; index += 2) {
          if (index === 2) {
            const waiting = pageHold;
            pageHold = null;
            if (waiting) await waiting;
          }
          const page = due.slice(index, index + 2);
          yield options.ownsCursor ? { resources: page, cursor: `provider-cursor-${offset + index + page.length}` } : { resources: page };
        }
      },
      webhook: {
        toleranceMs: 5 * 60_000,
        retryHorizonMs: 24 * 60 * 60_000,
        verify(request, secret) {
          const timestamp = request.headers.get("x-timestamp") ?? "";
          const deliveryId = request.headers.get("x-delivery") ?? "";
          const given = Buffer.from(request.headers.get("x-signature") ?? "", "hex");
          const expected = Buffer.from(webhookMac(secret, request, timestamp, deliveryId, request.raw), "hex");
          if (given.length !== expected.length || !timingSafeEqual(given, expected)) return null;
          const body = JSON.parse(Buffer.from(request.raw).toString("utf8")) as { events: { accountId: string; hint: string }[] };
          return { deliveryId, signedAt: Number(timestamp), events: body.events };
        },
      },
    },
  };
  function issue(accountId: string, expiresInSeconds: number | null, scopes: string[] | undefined, withRefresh: boolean): TokenResponse {
    const accessToken = `at-${randomUUID()}`;
    access.set(accessToken, accountId);
    if (options.now && expiresInSeconds !== null) accessExpiry.set(accessToken, options.now() + expiresInSeconds * 1000);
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
  /** Execute this conformance case against the supplied implementation. */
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
      proofAsked: 1,
      proofAnswered: 1,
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
    revocation: null,
    purgedAt: null,
    quietUntil: null,
    run: null,
    cursor: null,
    lastRun: null,
    hints: {},
    receipts: {},
    hintSeq: 0,
  };
}

/**
 * Contract tests for a `ConnectionStore`. `makeStore` returns a fresh, empty store. `accountRule`
 * is the application's binding rule: `exclusive` when one provider account may belong to one
 * connection only, `shared` when several may hold it. Each neighbour key differs from the main
 * one in exactly one part, so a store that drops any part of the key from its predicate fails.
 */
export function storeConformance(
  makeStore: () => Promise<ConnectionStore> | ConnectionStore,
  options: { accountRule: "exclusive" | "shared"; now?: () => number },
): ConformanceCase[] {
  const a: ConnectionKey = { tenantId: "tenant-a", connectionId: "conn-1", provider: "provider-1", subject: { kind: "user", userId: "user-1" } };
  const neighbours: ConnectionKey[] = [
    { ...a, tenantId: "tenant-b" },
    { ...a, connectionId: "conn-2" },
    { ...a, provider: "provider-2" },
    { ...a, subject: { kind: "user", userId: "user-2" } },
    { ...a, subject: { kind: "tenant" } },
  ];
  const b = neighbours[0]!;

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
      name: "accepts exactly one of 50 concurrent writers at one version, and stores that writer's document",
      async run() {
        const store = await makeStore();
        await store.write(a, sampleDoc(a, "0"), null);
        const base = (await store.read(a))!.version;
        const results = await Promise.all(Array.from({ length: 50 }, (_, i) => store.write(a, sampleDoc(a, `w${i}`), base)));
        const winners = results.flatMap((result, i) => (result === "written" ? [i] : []));
        check(winners.length === 1, `${winners.length} writers won`);
        check((await store.read(a))?.doc.record?.accountId === `account-w${winners[0]}`, "the stored document is not the winner's");
      },
    },
    {
      name: "keeps keys apart when they differ in tenant, connection, provider, user or subject kind only",
      async run() {
        const store = await makeStore();
        for (const [i, key] of neighbours.entries()) {
          check((await store.write(key, sampleDoc(key, `n${i}`), null)) === "written", `neighbour ${i} could not be created`);
        }
        const before = await Promise.all(neighbours.map((key) => store.read(key)));
        for (const [i, row] of before.entries()) {
          check(row !== null && sameKey(row.doc.key, neighbours[i]!) && row.doc.record?.accountId === `account-n${i}`, `neighbour ${i} did not read back as written`);
        }
        check((await store.read(a)) === null, "a read returned a neighbour's document");
        check((await store.write(a, sampleDoc(a, "mine"), null)) === "written", "a create beside neighbours was refused");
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
      name: "refuses a write whose deadline has passed and writes nothing",
      async run() {
        const store = await makeStore();
        // Adapters using a simulated clock can pass the same clock here.
        const at = (options.now ?? Date.now)();
        const pastDeadline = at - 60_000;
        const futureDeadline = at + 3_600_000;
        check((await store.write(a, sampleDoc(a, "late"), null, { notAfter: pastDeadline })) === "expired", "a write past its deadline was accepted");
        check((await store.read(a)) === null, "a write past its deadline was stored");
        check((await store.write(a, sampleDoc(a, "ok"), null, { notAfter: futureDeadline })) === "written", "a write before its deadline was refused");
        const stored = (await store.read(a))!;
        check((await store.write(a, sampleDoc(a, "late-update"), stored.version, { notAfter: pastDeadline })) === "expired", "an update past its deadline was accepted");
        check((await store.read(a))?.doc.record?.accountId === "account-ok", "an update past its deadline changed the document");
      },
    },
    {
      name: `applies the ${options.accountRule} account rule in the binding write`,
      async run() {
        const store = await makeStore();
        check((await store.write(b, sampleDoc(b, "held"), null, { bind: { accountId: "account-held" } })) === "written", "the first bind was refused");
        const second = await store.write(a, sampleDoc(a, "held"), null, { bind: { accountId: "account-held" } });
        if (options.accountRule === "shared") {
          check(second === "written", `a shared account was refused: ${second}`);
          return;
        }
        check(second === "account_claimed" || second === "not_permitted", `a second connection bound an exclusive account: ${second}`);
        check((await store.read(a)) === null, "a refused bind still wrote the document");
        check((await store.read(b))?.doc.record?.accountId === "account-held", "a refused bind changed the holder");
      },
    },
    {
      name: `applies the ${options.accountRule} account rule when the binding write updates an existing document`,
      async run() {
        // This is how a connect binds: the document exists from the claim, and the bind is an update.
        const store = await makeStore();
        const unbound = (key: ConnectionKey): ConnectionDoc => ({ ...sampleDoc(key, "unbound"), record: null, credentials: {} });
        for (const key of [a, b]) check((await store.write(key, unbound(key), null)) === "written", "an unbound document could not be created");
        const versionA = (await store.read(a))!.version;
        const versionB = (await store.read(b))!.version;
        check((await store.write(b, sampleDoc(b, "held"), versionB, { bind: { accountId: "account-held" } })) === "written", "the first bind by update was refused");
        const second = await store.write(a, sampleDoc(a, "held"), versionA, { bind: { accountId: "account-held" } });
        if (options.accountRule === "shared") {
          check(second === "written", `a shared account was refused on update: ${second}`);
          return;
        }
        check(second === "account_claimed" || second === "not_permitted", `a second connection bound an exclusive account by update: ${second}`);
        check((await store.read(a))?.doc.record === null, "a refused bind by update changed the document");
        check((await store.read(b))?.doc.record?.accountId === "account-held", "a refused bind by update changed the holder");
      },
    },
    {
      name: `two existing connections binding one account at once: ${options.accountRule === "exclusive" ? "exactly one is stored as holder" : "both are stored"}`,
      async run() {
        const store = await makeStore();
        const keys = neighbours.filter((key) => key.provider === a.provider);
        const unbound = (key: ConnectionKey): ConnectionDoc => ({ ...sampleDoc(key, "unbound"), record: null, credentials: {} });
        const versions: string[] = [];
        for (const key of keys) {
          await store.write(key, unbound(key), null);
          versions.push((await store.read(key))!.version);
        }
        const results = await Promise.all(keys.map((key, i) => store.write(key, sampleDoc(key, "raced"), versions[i]!, { bind: { accountId: "account-raced" } })));
        const holders = (await Promise.all(keys.map((key) => store.read(key)))).filter((row) => row?.doc.record?.accountId === "account-raced").length;
        const won = results.filter((result) => result === "written").length;
        check(holders === won, `${won} binds reported written but ${holders} documents hold the account`);
        check(options.accountRule === "exclusive" ? holders === 1 : holders === keys.length, `${holders} of ${keys.length} documents hold the account`);
      },
    },
    {
      name: `two connections binding one account at once: ${options.accountRule === "exclusive" ? "exactly one wins" : "both succeed"}`,
      async run() {
        const store = await makeStore();
        // Same provider, different tenant, connection, user or subject kind.
        const keys = neighbours.filter((key) => key.provider === a.provider);
        const results = await Promise.all(keys.map((key) => store.write(key, sampleDoc(key, "raced"), null, { bind: { accountId: "account-raced" } })));
        const won = results.filter((result) => result === "written").length;
        check(options.accountRule === "exclusive" ? won === 1 : won === keys.length, `${won} of ${keys.length} racing binds were written`);
      },
    },
    {
      name: "allows the same connection to rebind its own account on reconnect",
      async run() {
        const store = await makeStore();
        check((await store.write(a, sampleDoc(a, "held"), null, { bind: { accountId: "account-held" } })) === "written", "the initial bind was refused");
        const first = (await store.read(a))!;
        const reconnected = sampleDoc(a, "reconnected");
        reconnected.record!.accountId = "account-held";
        check((await store.write(a, reconnected, first.version, { bind: { accountId: "account-held" } })) === "written", "rebinding the same connection to its own account was refused");
        const updated = await store.read(a);
        check(updated?.doc.record?.accountId === "account-held" && updated.doc.record.grantRevision === "grant-reconnected", "the reconnected document was not stored");
      },
    },
    {
      name: `releases an account when its holder is retired and applies the ${options.accountRule} rule to the new holder`,
      async run() {
        const store = await makeStore();
        const c = neighbours[1]!;
        check((await store.write(b, sampleDoc(b, "held"), null, { bind: { accountId: "account-held" } })) === "written", "the first bind was refused");
        const held = (await store.read(b))!;
        const retired: ConnectionDoc = { ...held.doc, retiredAt: 2, credentials: {}, record: { ...held.doc.record!, credentialId: null } };
        check((await store.write(b, retired, held.version)) === "written", "retiring the holder was refused");
        check((await store.write(a, sampleDoc(a, "held"), null, { bind: { accountId: "account-held" } })) === "written", "binding an account whose prior holder retired was refused");
        check((await store.read(a))?.doc.record?.accountId === "account-held", "the new holder was not stored after retirement");
        const third = await store.write(c, sampleDoc(c, "held"), null, { bind: { accountId: "account-held" } });
        if (options.accountRule === "shared") {
          check(third === "written", `a shared account was refused after retirement: ${third}`);
          return;
        }
        check(third === "account_claimed" || third === "not_permitted", `a second active connection bound an exclusive account after retirement: ${third}`);
        check((await store.read(c)) === null, "a refused bind after retirement still wrote the document");
        check((await store.read(a))?.doc.record?.accountId === "account-held", "a refused bind after retirement changed the active holder");
      },
    },
    {
      name: `scopes the ${options.accountRule} account rule per provider`,
      async run() {
        const store = await makeStore();
        const otherProvider = neighbours[2]!;
        const otherProviderSecond: ConnectionKey = { ...otherProvider, tenantId: "tenant-b" };
        check((await store.write(a, sampleDoc(a, "held"), null, { bind: { accountId: "account-held" } })) === "written", "the first provider bind was refused");
        check((await store.write(otherProvider, sampleDoc(otherProvider, "held"), null, { bind: { accountId: "account-held" } })) === "written", "binding the same account id on another provider was refused");
        check((await store.read(otherProvider))?.doc.record?.accountId === "account-held", "the other provider's holder was not stored");
        const second = await store.write(otherProviderSecond, sampleDoc(otherProviderSecond, "held"), null, { bind: { accountId: "account-held" } });
        if (options.accountRule === "shared") {
          check(second === "written", `a shared account on another provider was refused: ${second}`);
          return;
        }
        check(second === "account_claimed" || second === "not_permitted", `a second connection on another provider bound an exclusive account: ${second}`);
        check((await store.read(otherProviderSecond)) === null, "a refused bind on another provider still wrote the document");
        check((await store.read(otherProvider))?.doc.record?.accountId === "account-held", "a refused bind on another provider changed the holder");
      },
    },
  ];
}

export interface FakeOAuthServer {
  /** Pass as `fetch`. Serves `POST <origin>/token` (RFC 6749) and `GET <origin>/userinfo` (`{ sub, active }`). */
  fetch: typeof fetch;
  origin: string;
  /** Create an authorization code for a simulated provider exchange. */
  code(accountId: string): string;
  calls: { token: number; userinfo: number };
  /** Status codes for the next token calls, in order; 200 once the list is empty. */
  tokenStatus: number[];
  /** Makes the next successful token answer unreadable (`truncated`) or carry `refresh_token: null`. */
  nextSuccess: ("truncated" | "null_refresh")[];
  /** The `redirect` mode of every token request received. */
  redirectModes: (string | undefined)[];
  /** The redirect URIs received with code exchanges. */
  redirectUris: (string | null)[];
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
    nextSuccess: [],
    redirectModes: [],
    redirectUris: [],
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
      server.redirectModes.push(init.redirect);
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
        server.redirectUris.push(form.get("redirect_uri"));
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
      const variant = server.nextSuccess.shift();
      if (variant === "truncated") return new Response('{"access_token":"at-', { status: 200, headers: { "content-type": "application/json" } });
      if (variant === "null_refresh") return json(200, { ...body, refresh_token: null });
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
 * `server.fetch`. `connect` completes a connect for the account the server will issue tokens
 * for and reports the account the connection was bound to.
 */
export function providerConformance(
  strategy: ProviderStrategy,
  setup: () => Promise<{
    server: Pick<FakeOAuthServer, "calls" | "tokenStatus" | "issued">;
    connect(accountId: string): Promise<{
      /** The account the connection was bound to, as the module recorded it. */
      accountId: string;
      accessToken(): Promise<{ accessToken: string }>;
      advancePastExpiry(): void;
      state(): Promise<string | undefined>;
    }>;
  }>,
): ConformanceCase[] {
  const fail = (message: string): never => {
    throw new Error(`provider conformance (${strategy.provider}): ${message}`);
  };
  const leaks = (error: unknown, issued: readonly string[]): boolean => {
    const shown = `${String(error)} ${JSON.stringify(error)} ${String((error as Error | undefined)?.cause ?? "")}`;
    return issued.some((token) => shown.includes(token));
  };
  const bindingCase: ConformanceCase = {
    name: "binds each connection to the account its own token belongs to",
    async run() {
      const { connect } = await setup();
      const one = await connect("account-1");
      const two = await connect("account-2");
      if (one.accountId !== "account-1") fail(`a token for account-1 was bound to ${one.accountId}`);
      if (two.accountId !== "account-2") fail(`a token for account-2 was bound to ${two.accountId}`);
      if (!(await one.accessToken()).accessToken) fail("no access token after connect");
      if ((await one.state()) !== "live") fail("connection is not live after connect");
    },
  };
  if (strategy.oauth.refreshTokens === "none") {
    return [bindingCase, {
      name: "requires reconnect on expiry without submitting a refresh",
      async run() {
        const { connect, server } = await setup();
        const connection = await connect("account-1");
        const tokenCalls = server.calls.token;
        connection.advancePastExpiry();
        const error = await connection.accessToken().then(() => null, (err: unknown) => err);
        if (!(error instanceof ConnectionError) || error.code !== "needs_reconnect") fail("expired token did not require reconnect");
        if (server.calls.token !== tokenCalls) fail("submitted a refresh for a no-refresh strategy");
        if ((await connection.state()) !== "needs_reconnect") fail("expired connection remained live");
      },
    }];
  }
  return [
    bindingCase,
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
        // A second account's refresh must be identified as that account, not as the first.
        const other = await connect("account-2");
        other.advancePastExpiry();
        if (!(await other.accessToken()).accessToken) fail("no token after refreshing a second account");
        if ((await other.state()) !== "live") fail("a second account's refreshed token was not identified as its own");
      },
    },
    {
      name: "keeps the grant live on a 503 and requires reconnect on a rejected grant",
      async run() {
        const { connect, server } = await setup();
        const connection = await connect("account-1");
        connection.advancePastExpiry();
        const before503 = server.calls.token;
        server.tokenStatus.push(503);
        const transient = await connection.accessToken().then(() => null, (error: unknown) => error);
        if (server.calls.token !== before503 + 1) fail("the provider did not receive one refresh for the 503");
        if (transient === null) fail("a 503 from the token endpoint returned a token past expiry");
        if (leaks(transient, server.issued)) fail("a token appears in a transient error");
        if ((await connection.state()) !== "live") fail("a 503 changed the connection state");
        const fresh = await connect("account-2");
        fresh.advancePastExpiry();
        const before400 = server.calls.token;
        server.tokenStatus.push(400);
        const terminal = await fresh.accessToken().then(() => null, (error: unknown) => error);
        if (server.calls.token !== before400 + 1) fail("the provider did not receive one refresh for the rejected grant");
        if (terminal === null) fail("a rejected grant returned a token");
        if (leaks(terminal, server.issued)) fail("a token appears in a terminal error");
        if ((await fresh.state()) !== "needs_reconnect") fail("a rejected grant did not move the connection to needs_reconnect");
      },
    },
  ];
}

export interface MemorySink {
  sink: ResourceSink;
  /** Pass as `purgeResources`. Deletes the key's rows and records the generation as seen. */
  purgeResources(key: ConnectionKey, fence: { generation: number }): Promise<void>;
  /** The external ids stored for a key. */
  ids(key: ConnectionKey): string[];
}

/** A reference sink: idempotent on external id, and fenced by the highest generation seen per key. */
export function createMemorySink(): MemorySink {
  const rows = new Map<string, Map<string, Resource>>();
  const highest = new Map<string, number>();
  return {
    sink: {
      async write(resources, context) {
        const id = text(context.key);
        if (context.fence.generation < (highest.get(id) ?? Number.NEGATIVE_INFINITY)) return { written: 0, fenced: true };
        highest.set(id, context.fence.generation);
        const stored = rows.get(id) ?? new Map<string, Resource>();
        rows.set(id, stored);
        let written = 0;
        for (const resource of resources) {
          if (!stored.has(resource.externalId)) written += 1;
          stored.set(resource.externalId, resource);
        }
        return { written, unchanged: resources.length - written };
      },
    },
    async purgeResources(key, fence) {
      const id = text(key);
      rows.delete(id);
      highest.set(id, Math.max(highest.get(id) ?? Number.NEGATIVE_INFINITY, fence.generation));
    },
    ids(key) {
      return [...(rows.get(text(key))?.keys() ?? [])];
    },
  };
}

/**
 * Contract tests for a `ResourceSink` and its `purgeResources`. `makeSink` returns a fresh,
 * empty sink with a way to count what it stores for a key.
 */
export function sinkConformance(
  makeSink: () => Promise<Pick<MemorySink, "sink" | "purgeResources"> & { count(key: ConnectionKey): Promise<number> | number }>,
): ConformanceCase[] {
  const fail = (message: string): never => {
    throw new Error(`sink conformance: ${message}`);
  };
  const a: ConnectionKey = { tenantId: "tenant-a", connectionId: "conn-1", provider: "provider-1", subject: { kind: "tenant" } };
  const b: ConnectionKey = { ...a, tenantId: "tenant-b" };
  const page = (...ids: string[]): Resource[] => ids.map((externalId) => ({ externalId, occurredAt: new Date(1_700_000_000_000) }));
  const context = (key: ConnectionKey, generation: number) => ({ key, accountId: "account-1", fence: { runId: `run-${generation}`, generation, grantRevision: "grant-1" }, pageIndex: 0 });
  return [
    {
      name: "writes a page once however often it is delivered",
      async run() {
        const s = await makeSink();
        const first = await s.sink.write(page("r1", "r2"), context(a, 5));
        const again = await s.sink.write(page("r1", "r2"), context(a, 5));
        if (first.written !== 2 || first.fenced) fail("the first write of two resources did not report two written");
        if (again.written !== 0 || again.unchanged !== 2) fail("a repeated page was not reported as two unchanged");
        if ((await s.count(a)) !== 2) fail("a repeated page changed the stored count");
      },
    },
    {
      name: "refuses a write from an older run once a newer one has written",
      async run() {
        const s = await makeSink();
        await s.sink.write(page("r1"), context(a, 5));
        await s.sink.write(page("r2"), context(a, 7));
        const late = await s.sink.write(page("r3"), context(a, 5));
        if (late.fenced !== true || late.written !== 0) fail("a write with a lower generation was accepted");
        if ((await s.count(a)) !== 2) fail("a fenced write changed stored state");
      },
    },
    {
      name: "refuses a write that arrives after purge",
      async run() {
        const s = await makeSink();
        await s.sink.write(page("r1", "r2"), context(a, 5));
        await s.purgeResources(a, { generation: 6 });
        if ((await s.count(a)) !== 0) fail("purge left resources");
        const late = await s.sink.write(page("r3"), context(a, 5));
        if (late.fenced !== true) fail("a write from before the purge was accepted after it");
        if ((await s.count(a)) !== 0) fail("a write after purge was stored");
        await s.purgeResources(a, { generation: 6 });
      },
    },
    {
      name: "keeps two tenants' resources and generations apart",
      async run() {
        const s = await makeSink();
        await s.sink.write(page("r1"), context(a, 9));
        const other = await s.sink.write(page("r1"), context(b, 1));
        if (other.fenced || other.written !== 1) fail("one tenant's generation fenced another tenant's write");
        await s.purgeResources(a, { generation: 10 });
        if ((await s.count(b)) !== 1) fail("purging one tenant deleted another tenant's resources");
      },
    },
  ];
}
