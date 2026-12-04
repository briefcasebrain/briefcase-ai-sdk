import { randomBytes } from "node:crypto";

import { describe, expect, it } from "vitest";

import {
  aesGcmSealer,
  connectionHealth,
  ConnectionError,
  createConnections,
  sameKey,
  OAuthTokenError,
  type ConnectionKey,
  type ConnectionStore,
  type Hosts,
  type Resource,
  type ResourceSink,
  type Sealer,
  type SinkContext,
  type ConnectionView,
  type ProviderStrategy,
  type Subject,
} from "../src/connections/index.js";
import {
  createFakeOAuthServer,
  createFakeProvider,
  createMemorySink,
  createMemoryStore,
  providerConformance,
  sinkConformance,
  storeConformance,
  type MemoryStore,
} from "../src/connections/testing.js";

const SEAL_KEY = randomBytes(32);
const STATE_KEY = randomBytes(32);
const LEASE = 60_000;
const HOUR = 3_600_000;
const RUN_LEASE = 5 * 60_000;
const DAY = 24 * HOUR;

/** A sink that records every write and is idempotent on external id. */
function recordingSink() {
  const rows = new Map<string, Resource>();
  const calls: { ids: string[]; context: SinkContext }[] = [];
  const sink: ResourceSink & { reject?: number; defer?: number; fail?: number } = {
    async write(resources, context) {
      if (sink.fail) {
        sink.fail -= 1;
        throw new TypeError("sink unavailable");
      }
      calls.push({ ids: resources.map((r) => r.externalId), context });
      // The first `reject` or `defer` resources of a page are not stored and are reported as such.
      const skipped = (sink.reject ?? 0) + (sink.defer ?? 0);
      let written = 0;
      let unchanged = 0;
      for (const resource of resources.slice(skipped)) {
        if (rows.has(resource.externalId)) unchanged += 1;
        else written += 1;
        rows.set(resource.externalId, resource);
      }
      return { written, unchanged, ...(sink.reject ? { rejected: sink.reject } : {}), ...(sink.defer ? { deferred: sink.defer } : {}) };
    },
  };
  return { sink, rows, calls };
}

const at = (h: { clock: { t: number } }, offsetMs: number) => new Date(h.clock.t + offsetMs);
const five = (h: { clock: { t: number } }) => [1, 2, 3, 4, 5].map((n) => ({ externalId: `r${n}`, occurredAt: at(h, -n * 1000) })).reverse();
const tick = (ms = 5) => new Promise((resolve) => setTimeout(resolve, ms));

type ProviderOptions = Parameters<typeof createFakeProvider>[0];

function harness(options: { provider?: ProviderOptions; store?: MemoryStore; wrap?: (store: ConnectionStore) => ConnectionStore; sealer?: boolean | Sealer; hosts?: Partial<Hosts>; revocationAttempts?: number } = {}) {
  const scheduled: { task: () => void; delayMs: number }[] = [];
  const clock = { t: 1_700_000_000_000 };
  const store = options.store ?? createMemoryStore({ now: () => clock.t });
  const provider = createFakeProvider({ ...options.provider, now: () => clock.t });
  const gate: { client: null | (() => Promise<void>) } = { client: null };
  const make = (wrap?: (store: ConnectionStore) => ConnectionStore, sealer: boolean | Sealer = true) =>
    createConnections({
      store: wrap ? wrap(store) : store,
      strategies: [provider.strategy],
      hosts: {
        async client() {
          await gate.client?.();
          return { clientId: "client-1", clientSecret: "client-secret" };
        },
        ...options.hosts,
      },
      stateKey: () => STATE_KEY,
      ...(sealer ? { sealer: sealer === true ? aesGcmSealer({ keyProvider: () => SEAL_KEY }) : sealer } : {}),
      runLeaseMs: RUN_LEASE,
      revocationAttempts: options.revocationAttempts ?? 1,
      schedule: (task, delayMs) => {
        scheduled.push({ task, delayMs });
      },
      now: () => clock.t,
      sleep: async (ms) => {
        await new Promise((resolve) => setTimeout(resolve, 1));
        clock.t += ms;
      },
      refreshLeaseMs: LEASE,
    });
  const connections = make(options.wrap, options.sealer ?? true);
  const handle = (tenantId: string, connectionId = "conn-1", subject: Subject = { kind: "tenant" }) =>
    connections.forTenant(tenantId, subject).connection(provider.strategy.provider, connectionId);

  async function begin(tenantId: string, connectionId = "conn-1", subject: Subject = { kind: "tenant" }) {
    const started = await handle(tenantId, connectionId, subject).beginConnect({ actorId: "actor-1", redirectUri: "https://app.test/callback" });
    return { state: new URL(started.authorizeUrl).searchParams.get("state")!, cookieValue: started.cookie.value, url: new URL(started.authorizeUrl), cookie: started.cookie };
  }
  async function connect(tenantId: string, accountId: string, connectionId = "conn-1", codeOptions: Parameters<typeof provider.code>[1] = {}) {
    const started = await begin(tenantId, connectionId);
    const result = await connections.completeConnect({
      ...started,
      code: provider.code(accountId, codeOptions),
      session: { tenantId, subject: { kind: "tenant" }, actorId: "actor-1" },
      authorize: () => true,
    });
    if (result.status !== "connected") throw new Error(`connect rejected: ${result.reason}`);
    return { ...result, expect: { grantRevision: result.grantRevision, accountId: result.accountId } };
  }
  const doc = (tenantId: string, connectionId = "conn-1") =>
    Object.values(store.dump()).find((d) => d.key.tenantId === tenantId && d.key.connectionId === connectionId);
  return { clock, store, provider, connections, make, handle, begin, connect, doc, gate, scheduled };
}

async function code(promise: Promise<unknown>): Promise<string> {
  try {
    await promise;
  } catch (error) {
    return error instanceof ConnectionError ? error.code : `other:${String(error)}`;
  }
  return "resolved";
}

/** A store whose process dies after `writes` successful writes: every later call throws. */
function dyingStore(writes: number) {
  let left = writes;
  return (inner: ConnectionStore): ConnectionStore => ({
    async read(key) {
      if (left <= 0) throw new Error("process died");
      return inner.read(key);
    },
    async write(key, doc, version, options) {
      if (left <= 0) throw new Error("process died");
      const result = await inner.write(key, doc, version, options);
      if (result === "written") left -= 1;
      return result;
    },
  });
}

function rewriteState(state: string, change: (payload: Record<string, unknown>) => void): string {
  const [encoded, mac] = state.split(".");
  const payload = JSON.parse(Buffer.from(encoded!, "base64url").toString("utf8")) as Record<string, unknown>;
  change(payload);
  return `${Buffer.from(JSON.stringify(payload)).toString("base64url")}.${mac}`;
}

describe("tenant isolation", () => {
  it("gives another tenant nothing for the same connection id and provider", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    const other = h.handle("tenant-b");
    expect(await other.load()).toBeNull();
    expect(await code(other.accessToken(a.expect))).toBe("not_connected");
    expect(await code(other.verify())).toBe("not_connected");
    await other.disconnect();
    expect((await h.handle("tenant-a").load())?.state).toBe("live");
    expect((await h.handle("tenant-a").accessToken(a.expect)).accessToken).toMatch(/^at-/);
  });

  it("keeps a user-scoped connection apart from the tenant-scoped one with the same id", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    const user = h.handle("tenant-a", "conn-1", { kind: "user", userId: "user-9" });
    expect(await user.load()).toBeNull();
    expect(await code(user.accessToken(a.expect))).toBe("not_connected");
  });

  it("fails closed when the store ignores the tenant", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    const blind = (inner: ConnectionStore): ConnectionStore => ({
      read: (key) => inner.read({ ...key, tenantId: "tenant-a" }),
      write: (key, doc, version, options) => inner.write({ ...key, tenantId: "tenant-a" }, doc, version, options),
    });
    const before = JSON.stringify(h.store.dump());
    const viaBlind = h.make(blind).forTenant("tenant-b", { kind: "tenant" }).connection("fake", "conn-1");
    expect(await code(viaBlind.load())).toBe("tenant_boundary");
    expect(await code(viaBlind.accessToken(a.expect))).toBe("tenant_boundary");
    expect(await code(viaBlind.verify())).toBe("tenant_boundary");
    expect(await code(viaBlind.disconnect())).toBe("tenant_boundary");
    expect(await code(viaBlind.beginConnect({ actorId: "x", redirectUri: "https://app.test/callback" }))).toBe("tenant_boundary");
    expect(JSON.stringify(h.store.dump())).toBe(before);
  });

  it("conformance accepts a store using date-valued deadlines", async () => {
    const now = () => Date.UTC(2030, 0, 1);
    const make = (): ConnectionStore => {
      const inner = createMemoryStore({ now });
      return {
        read: inner.read.bind(inner),
        write(key, doc, version, options) {
          if (options?.notAfter !== undefined) {
            expect(Math.abs(options.notAfter - now())).toBeLessThanOrEqual(DAY);
            new Date(options.notAfter).toISOString();
          }
          return inner.write(key, doc, version, options);
        },
      };
    };
    for (const check of storeConformance(make, { accountRule: "exclusive", now })) await check.run();
  });

  it.each(["same holder", "retired holder", "other provider"] as const)("conformance detects rejection of a valid binding: %s", async (fault) => {
    const make = (): ConnectionStore => {
      const inner = createMemoryStore();
      return {
        read: inner.read.bind(inner),
        async write(key, doc, version, options) {
          if (options?.bind) {
            for (const holder of Object.values(inner.dump())) {
              if (holder.record?.accountId !== options.bind.accountId) continue;
              if ((fault === "same holder" && sameKey(holder.key, key)) ||
                  (fault === "retired holder" && holder.retiredAt !== null) ||
                  (fault === "other provider" && holder.key.provider !== key.provider)) return "account_claimed";
            }
          }
          return inner.write(key, doc, version, options);
        },
      };
    };
    const failures = await Promise.all(storeConformance(make, { accountRule: "exclusive" })
      .map((check) => check.run().then(() => false, () => true)));
    expect(failures).toContain(true);
  });

  it("the reference store passes store conformance", async () => {
    for (const test of storeConformance(createMemoryStore, { accountRule: "exclusive" })) await test.run();
    for (const test of storeConformance(() => createMemoryStore({ accountRule: "shared" }), { accountRule: "shared" })) await test.run();
  });

  it.each([
    ["the tenant", (key: ConnectionKey): ConnectionKey => ({ ...key, tenantId: "one" })],
    ["the connection id", (key: ConnectionKey): ConnectionKey => ({ ...key, connectionId: "one" })],
    ["the provider", (key: ConnectionKey): ConnectionKey => ({ ...key, provider: "one" })],
    ["the user id", (key: ConnectionKey): ConnectionKey => ({ ...key, subject: key.subject.kind === "user" ? { kind: "user", userId: "one" } : key.subject })],
    ["the subject", (key: ConnectionKey): ConnectionKey => ({ ...key, subject: { kind: "tenant" } })],
  ])("store conformance fails a store that drops %s from its key", async (_name, collapse) => {
    const broken = (): ConnectionStore => {
      const inner = createMemoryStore();
      return { read: (key) => inner.read(collapse(key)), write: (key, doc, version, options) => inner.write(collapse(key), doc, version, options) };
    };
    const outcomes = await Promise.all(storeConformance(broken, { accountRule: "exclusive" }).map((test) => test.run().then(() => "pass", () => "fail")));
    expect(outcomes).toContain("fail");
  });

  it.each([
    ["ignores the binding rule", (inner: MemoryStore): ConnectionStore => ({ read: (k) => inner.read(k), write: (k, d, v, o) => inner.write(k, d, v, o?.notAfter !== undefined ? { notAfter: o.notAfter } : undefined) })],
    ["ignores the write deadline", (inner: MemoryStore): ConnectionStore => ({ read: (k) => inner.read(k), write: (k, d, v, o) => inner.write(k, d, v, o?.bind ? { bind: o.bind } : undefined) })],
    ["refuses every neighbour", (inner: MemoryStore): ConnectionStore => ({ read: (k) => inner.read(k), write: async (k, d, v, o) => (k.tenantId === "tenant-a" && k.connectionId === "conn-1" && k.provider === "provider-1" && k.subject.kind === "user" && k.subject.userId === "user-1" ? inner.write(k, d, v, o) : "conflict") })],
  ])("store conformance fails a store that %s", async (_name, wrap) => {
    const outcomes = await Promise.all(storeConformance(() => wrap(createMemoryStore()), { accountRule: "exclusive" }).map((test) => test.run().then(() => "pass", () => "fail")));
    expect(outcomes).toContain("fail");
  });

  it("a handle's key cannot be changed through the handle, a loaded view, or the authorize callback", async () => {
    const h = await harness();
    await h.connect("tenant-b", "acct-2");
    const started = await h.begin("tenant-a");
    const result = await h.connections.completeConnect({
      ...started,
      code: h.provider.code("acct-1"),
      session: { tenantId: "tenant-a", subject: { kind: "tenant" }, actorId: "actor-1" },
      authorize: (verified) => {
        verified.key.tenantId = "tenant-b";
        return true;
      },
    });
    expect(result).toMatchObject({ status: "connected", key: { tenantId: "tenant-a" } });
    const a = h.handle("tenant-a");
    const loaded = (await a.load())!;
    loaded.key.tenantId = "tenant-b";
    loaded.key.subject = { kind: "user", userId: "x" };
    expect(() => { (a.key as { tenantId: string }).tenantId = "tenant-b"; }).toThrow();
    expect(() => { (a.key.subject as { kind: string }).kind = "user"; }).toThrow();
    await a.disconnect();
    expect((await h.handle("tenant-b").load())?.state).toBe("live");
    expect((await h.handle("tenant-a").load())?.state).toBe("revoked");
  });

  it("a subject with extra fields names the same connection as the plain one", async () => {
    const h = await harness();
    const padded = { kind: "user", userId: "user-9", role: "admin" } as Subject;
    const plain: Subject = { kind: "user", userId: "user-9" };
    const started = await h.handle("tenant-a", "conn-1", padded).beginConnect({ actorId: "actor-1", redirectUri: "https://app.test/callback" });
    const result = await h.connections.completeConnect({
      state: new URL(started.authorizeUrl).searchParams.get("state")!,
      cookieValue: started.cookie.value,
      code: h.provider.code("acct-1"),
      session: { tenantId: "tenant-a", subject: padded, actorId: "actor-1" },
      authorize: () => true,
    });
    expect(result.status).toBe("connected");
    expect((await h.handle("tenant-a", "conn-1", padded).disconnect()).status).toBe("retired");
    expect((await h.handle("tenant-a", "conn-1", plain).load())?.state).toBe("revoked");
    expect(Object.keys(h.store.dump())).toHaveLength(1);
  });

  it("refuses a handle without a tenant, connection, provider or subject", async () => {
    const h = await harness();
    expect(() => h.connections.forTenant("", { kind: "tenant" }).connection("fake", "c")).toThrow(/invalid_argument/);
    expect(() => h.connections.forTenant("t", { kind: "tenant" }).connection("fake", "")).toThrow(/invalid_argument/);
    expect(() => h.connections.forTenant("t", undefined as unknown as Subject).connection("fake", "c")).toThrow(/invalid_argument/);
    expect(() => h.connections.forTenant("t", { kind: "user" } as unknown as Subject).connection("fake", "c")).toThrow(/invalid_argument/);
  });
});

describe("connect", () => {
  it("sends PKCE S256 and sets a callback-scoped HttpOnly cookie", async () => {
    const h = await harness();
    const started = await h.begin("tenant-a");
    expect(started.url.searchParams.get("code_challenge_method")).toBe("S256");
    expect(started.url.searchParams.get("code_challenge")).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(started.cookie.attributes).toEqual({ httpOnly: true, secure: true, sameSite: "lax", path: "/callback", maxAgeSeconds: 600 });
  });

  it("refuses a strategy that sets a reserved authorize parameter", () => {
    const provider = createFakeProvider();
    const strategy: ProviderStrategy = { ...provider.strategy, oauth: { ...provider.strategy.oauth, extraAuthorizeParams: { redirect_uri: "https://evil.test" } } };
    expect(() => createConnections({ store: createMemoryStore(), strategies: [strategy], hosts: { client: () => ({ clientId: "c", clientSecret: "s" }) }, stateKey: () => STATE_KEY })).toThrow(/invalid_strategy/);
  });

  it.each([
    ["tenant", (p: Record<string, unknown>) => { (p.key as ConnectionKey).tenantId = "tenant-b"; }],
    ["actor", (p: Record<string, unknown>) => { p.actor = "actor-2"; }],
    ["deadline", (p: Record<string, unknown>) => { p.exp = (p.exp as number) + HOUR; }],
    ["issue time", (p: Record<string, unknown>) => { p.iat = (p.iat as number) + 1; }],
    ["scopes", (p: Record<string, unknown>) => { p.scopes = ["read", "write"]; }],
    ["client", (p: Record<string, unknown>) => { p.clientId = "client-2"; }],
    ["redirect", (p: Record<string, unknown>) => { p.redirectUri = "https://evil.test/callback"; }],
    ["target", (p: Record<string, unknown>) => { p.target = { grantRevision: "g", accountId: "acct-x" }; }],
  ])("rejects a state whose %s was rewritten", async (_name, change) => {
    const h = await harness();
    const started = await h.begin("tenant-a");
    const result = await h.connections.completeConnect({
      state: rewriteState(started.state, change),
      cookieValue: started.cookieValue,
      code: h.provider.code("acct-1"),
      session: { tenantId: "tenant-b", subject: { kind: "tenant" }, actorId: "actor-2" },
      authorize: () => true,
    });
    expect(result).toEqual({ status: "rejected", reason: "bad_state" });
    expect(h.provider.calls.exchange).toBe(0);
  });

  it.each([
    ["tenant", { tenantId: "tenant-b", subject: { kind: "tenant" } as Subject, actorId: "actor-1" }],
    ["actor", { tenantId: "tenant-a", subject: { kind: "tenant" } as Subject, actorId: "actor-2" }],
    ["subject", { tenantId: "tenant-a", subject: { kind: "user", userId: "u" } as Subject, actorId: "actor-1" }],
  ])("rejects a callback whose session %s differs from the signed one", async (_name, session) => {
    const h = await harness();
    const started = await h.begin("tenant-a");
    const result = await h.connections.completeConnect({ ...started, code: h.provider.code("acct-1"), session, authorize: () => true });
    expect(result).toEqual({ status: "rejected", reason: "session_mismatch" });
    expect(h.provider.calls.exchange).toBe(0);
    expect(h.store.dump()).toEqual({});
  });

  it("rejects a missing or different cookie nonce", async () => {
    const h = await harness();
    const first = await h.begin("tenant-a");
    const second = await h.begin("tenant-a");
    const session = { tenantId: "tenant-a", subject: { kind: "tenant" } as Subject, actorId: "actor-1" };
    for (const cookieValue of [undefined, second.cookieValue]) {
      const result = await h.connections.completeConnect({ state: first.state, cookieValue, code: h.provider.code("acct-1"), session, authorize: () => true });
      expect(result).toEqual({ status: "rejected", reason: "bad_nonce" });
    }
  });

  it("asks the application to authorize before exchanging the code", async () => {
    const h = await harness();
    const started = await h.begin("tenant-a");
    const result = await h.connections.completeConnect({ ...started, code: h.provider.code("acct-1"), session: { tenantId: "tenant-a", subject: { kind: "tenant" }, actorId: "actor-1" }, authorize: () => false });
    expect(result).toEqual({ status: "rejected", reason: "not_authorized" });
    expect(h.provider.calls.exchange).toBe(0);
  });

  it("completes a callback once", async () => {
    const h = await harness();
    const started = await h.begin("tenant-a");
    const input = { ...started, session: { tenantId: "tenant-a", subject: { kind: "tenant" } as Subject, actorId: "actor-1" }, authorize: () => true };
    expect((await h.connections.completeConnect({ ...input, code: h.provider.code("acct-1") })).status).toBe("connected");
    expect(await h.connections.completeConnect({ ...input, code: h.provider.code("acct-1") })).toEqual({ status: "rejected", reason: "replayed" });
    expect(h.provider.calls.exchange).toBe(1);
  });

  it("rejects a callback after its signed deadline, and one that verifies before it and claims after", async () => {
    const h = await harness();
    const session = { tenantId: "tenant-a", subject: { kind: "tenant" } as Subject, actorId: "actor-1" };
    const late = await h.begin("tenant-a");
    h.clock.t += 10 * 60_000 + 1;
    expect(await h.connections.completeConnect({ ...late, code: h.provider.code("acct-1"), session, authorize: () => true })).toEqual({ status: "rejected", reason: "expired" });

    const paused = await h.begin("tenant-a");
    const result = await h.connections.completeConnect({
      ...paused,
      code: h.provider.code("acct-1"),
      session,
      authorize: () => {
        h.clock.t += 10 * 60_000 + 1;
        return true;
      },
    });
    expect(result).toEqual({ status: "rejected", reason: "too_late" });
    expect(h.provider.calls.exchange).toBe(0);
  });

  it("stores nothing when the provider cannot say whose token it is", async () => {
    const h = await harness();
    for (const script of ["unavailable", "inactive", { accountId: "acct-1", active: false }] as const) {
      h.provider.identifyScript.push(script);
      const started = await h.begin("tenant-a");
      const result = await h.connections.completeConnect({ ...started, code: h.provider.code("acct-1"), session: { tenantId: "tenant-a", subject: { kind: "tenant" }, actorId: "actor-1" }, authorize: () => true });
      expect(result).toEqual({ status: "rejected", reason: "retry_connect" });
      expect(h.doc("tenant-a")?.credentials).toEqual({});
      expect(h.doc("tenant-a")?.record).toBeNull();
    }
  });

  it("refuses an account another tenant holds, and leaves no credential", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    const started = await h.begin("tenant-b");
    const result = await h.connections.completeConnect({ ...started, code: h.provider.code("acct-1"), session: { tenantId: "tenant-b", subject: { kind: "tenant" }, actorId: "actor-1" }, authorize: () => true });
    expect(result).toEqual({ status: "rejected", reason: "account_claimed" });
    expect(h.doc("tenant-b")?.credentials).toEqual({});
    expect(h.doc("tenant-b")?.record).toBeNull();
  });

  it("refuses a reconnect that names another account and keeps serving the first", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    const started = await h.begin("tenant-a");
    const result = await h.connections.completeConnect({ ...started, code: h.provider.code("acct-2"), session: { tenantId: "tenant-a", subject: { kind: "tenant" }, actorId: "actor-1" }, authorize: () => true });
    expect(result).toEqual({ status: "rejected", reason: "account_changed" });
    expect(Object.keys(h.doc("tenant-a")!.credentials)).toHaveLength(1);
    expect((await h.handle("tenant-a").accessToken(a.expect)).accessToken).toMatch(/^at-/);
  });

  it("a reconnect replaces the grant and deletes the old credential", async () => {
    const h = await harness();
    const first = await h.connect("tenant-a", "acct-1");
    const second = await h.connect("tenant-a", "acct-1");
    expect(second.grantRevision).not.toBe(first.grantRevision);
    expect(Object.keys(h.doc("tenant-a")!.credentials)).toHaveLength(1);
    expect(await code(h.handle("tenant-a").accessToken(first.expect))).toBe("grant_changed");
    expect((await h.handle("tenant-a").accessToken(second.expect)).accessToken).toMatch(/^at-/);
  });

  it("refuses a callback whose target grant was replaced after it was minted", async () => {
    const h = await harness();
    const session = { tenantId: "tenant-a", subject: { kind: "tenant" } as Subject, actorId: "actor-1" };
    const beforeAnyRow = await h.begin("tenant-a");
    const first = await h.connect("tenant-a", "acct-1");
    expect(await h.connections.completeConnect({ ...beforeAnyRow, code: h.provider.code("acct-1"), session, authorize: () => true })).toEqual({ status: "rejected", reason: "target_changed" });
    const stale = await h.begin("tenant-a");
    const second = await h.connect("tenant-a", "acct-1");
    expect(await h.connections.completeConnect({ ...stale, code: h.provider.code("acct-1"), session, authorize: () => true })).toEqual({ status: "rejected", reason: "target_changed" });
    expect(second.grantRevision).not.toBe(first.grantRevision);
    expect(h.doc("tenant-a")!.record?.grantRevision).toBe(second.grantRevision);
    expect(Object.keys(h.doc("tenant-a")!.credentials)).toHaveLength(1);
    expect(h.provider.calls.exchange).toBe(2);
  });

  it("refuses a callback that was minted before the connection was disconnected", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    const started = await h.begin("tenant-a");
    await h.handle("tenant-a").disconnect();
    const result = await h.connections.completeConnect({ ...started, code: h.provider.code("acct-1"), session: { tenantId: "tenant-a", subject: { kind: "tenant" }, actorId: "actor-1" }, authorize: () => true });
    expect(result).toEqual({ status: "rejected", reason: "retired" });
    expect(h.doc("tenant-a")?.credentials).toEqual({});
    expect(h.provider.calls.exchange).toBe(1);
  });

  it("a disconnect during a first connect leaves nothing and bars the callback", async () => {
    const h = await harness();
    const started = await h.begin("tenant-a");
    h.gate.client = async () => {
      h.gate.client = null;
      await h.handle("tenant-a").disconnect();
    };
    const result = await h.connections.completeConnect({ ...started, code: h.provider.code("acct-1"), session: { tenantId: "tenant-a", subject: { kind: "tenant" }, actorId: "actor-1" }, authorize: () => true });
    expect(result).toEqual({ status: "rejected", reason: "retired" });
    expect(h.doc("tenant-a")?.credentials).toEqual({});
    expect((await h.handle("tenant-a").load())?.state).toBe("revoked");
  });

  it("a credential sealed for a connection that was disconnected meanwhile is not stored", async () => {
    const h = await harness();
    const started = await h.begin("tenant-a");
    // The disconnect lands after the claim (write 1) and before the sealed credential would be saved.
    let writes = 0;
    const racing = h.make((inner) => ({
      read: (key) => inner.read(key),
      async write(key, doc, version, options) {
        const result = await inner.write(key, doc, version, options);
        writes += 1;
        if (writes === 1) await h.handle("tenant-a").disconnect();
        if (writes === 2) throw new Error("process died");
        return result;
      },
    }));
    await racing.completeConnect({ ...started, code: h.provider.code("acct-1"), session: { tenantId: "tenant-a", subject: { kind: "tenant" }, actorId: "actor-1" }, authorize: () => true }).catch(() => undefined);
    expect(h.provider.calls.exchange).toBe(1);
    expect(h.doc("tenant-a")!.retiredAt).not.toBeNull();
    expect(h.doc("tenant-a")!.credentials).toEqual({});
  });

  it.each([1, 2, 3])("a process that dies after store write %i of a connect never leaves a served, unproved credential", async (writes) => {
    const h = await harness();
    const dying = h.make(dyingStore(writes));
    const started = await h.begin("tenant-a");
    const attempt = dying.completeConnect({ ...started, code: h.provider.code("acct-1"), session: { tenantId: "tenant-a", subject: { kind: "tenant" }, actorId: "actor-1" }, authorize: () => true });
    const outcome = await attempt.then((r) => r.status, () => "died");
    const stored = h.doc("tenant-a")!;
    if (stored.record) {
      expect(writes).toBe(3);
      expect(stored.record.proof).toMatchObject({ result: "proved", credentialId: stored.record.credentialId });
      expect(Object.keys(stored.credentials)).toEqual([stored.record.credentialId]);
    } else {
      expect(outcome).toBe("died");
      expect(await code(h.handle("tenant-a").accessToken({ grantRevision: "any", accountId: "acct-1" }))).toBe("not_connected");
      // The orphan is removed by the next claim after the signed deadline plus the clock skew allowance.
      h.clock.t += 11 * 60_000 + 1;
      await h.connect("tenant-a", "acct-1");
      expect(Object.keys(h.doc("tenant-a")!.credentials)).toHaveLength(1);
    }
  });
});

describe("tokens and refresh", () => {
  it("returns the stored token without calling the provider while it is fresh", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    const one = await h.handle("tenant-a").accessToken(a.expect);
    const two = await h.handle("tenant-a").accessToken(a.expect);
    expect(two).toEqual(one);
    expect(h.provider.calls.refresh).toBe(0);
  });

  it("refuses a caller admitted for another grant or account", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    expect(await code(h.handle("tenant-a").accessToken({ ...a.expect, grantRevision: "older" }))).toBe("grant_changed");
    expect(await code(h.handle("tenant-a").accessToken({ ...a.expect, accountId: "acct-2" }))).toBe("grant_changed");
  });

  it("refreshes near expiry, proves the new token, and deletes the old credential", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    const before = await h.handle("tenant-a").accessToken(a.expect);
    h.clock.t += HOUR;
    const after = await h.handle("tenant-a").accessToken(a.expect);
    expect(after.accessToken).not.toBe(before.accessToken);
    expect(h.provider.calls.refresh).toBe(1);
    const stored = h.doc("tenant-a")!;
    expect(Object.keys(stored.credentials)).toEqual([after.credentialId]);
    expect(stored.record?.proof).toMatchObject({ result: "proved", credentialId: after.credentialId });
    expect(stored.refresh).toBeNull();
  });

  it.each([2, 50])("%i racing requests submit the refresh token once", async (callers) => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    const tokens = await Promise.all(Array.from({ length: callers }, () => h.handle("tenant-a").accessToken(a.expect)));
    expect(h.provider.calls.refresh).toBe(1);
    expect(new Set(tokens.map((t) => t.accessToken)).size).toBe(1);
    expect(Object.keys(h.doc("tenant-a")!.credentials)).toHaveLength(1);
  });

  it.each([
    ["another account", { accountId: "acct-other" }, "account_mismatch"],
    ["inactive", "inactive" as const, "refreshed_token_inactive"],
  ])("a refreshed token that identifies as %s is not published", async (_name, script, reason) => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    h.provider.identifyScript.push(script);
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("needs_reconnect");
    const stored = h.doc("tenant-a")!;
    expect(stored.record).toMatchObject({ state: "needs_reconnect", reason });
    expect(Object.keys(stored.credentials)).toEqual([stored.record!.credentialId]);
    expect(h.provider.calls.refresh).toBe(1);
  });

  it("an unavailable proof keeps the rotated token, never demands a reconnect, and resumes without a second refresh", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    for (let i = 0; i < 10; i += 1) {
      h.provider.identifyScript.push("unavailable");
      expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("provider_unavailable");
      h.clock.t += 5 * LEASE;
    }
    const stored = h.doc("tenant-a")!;
    expect(stored.record?.state).toBe("live");
    expect(stored.refresh?.phase).toBe("saved");
    expect(Object.keys(stored.credentials)).toHaveLength(2);
    const token = await h.handle("tenant-a").accessToken(a.expect);
    expect(h.provider.calls.refresh).toBe(1);
    expect(token.credentialId).toBe(stored.refresh!.credentialId);
    expect(Object.keys(h.doc("tenant-a")!.credentials)).toEqual([token.credentialId]);
  });

  it("returns the current token during an outage while it is still valid", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    const before = await h.handle("tenant-a").accessToken(a.expect);
    h.clock.t += HOUR - 4 * 60_000; // inside the 5 minute skew, not yet expired
    h.provider.refreshScript.push("transient");
    expect((await h.handle("tenant-a").accessToken(a.expect)).accessToken).toBe(before.accessToken);
    expect(h.doc("tenant-a")!.record?.state).toBe("live");
  });

  it("provider errors that are answers never use up a rotating token's allowance", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    for (let i = 0; i < 5; i += 1) {
      h.provider.refreshScript.push("transient");
      expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("provider_unavailable");
    }
    expect(h.doc("tenant-a")!.unanswered).toBeNull();
    expect((await h.handle("tenant-a").accessToken(a.expect)).accessToken).toMatch(/^at-/);
    expect(h.provider.calls.refresh).toBe(6);
  });

  it("a terminal rejection moves to needs_reconnect", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    h.provider.refreshScript.push("terminal");
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("needs_reconnect");
    expect(h.doc("tenant-a")!.record).toMatchObject({ state: "needs_reconnect", reason: "refresh_rejected" });
  });

  it("submits a rotating refresh token at most twice without an answer, then stops sending", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    h.provider.refreshScript.push("drop", "drop");
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("provider_unavailable");
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("provider_unavailable");
    expect(h.doc("tenant-a")!.unanswered?.count).toBe(2);
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("needs_reconnect");
    expect(h.provider.calls.refresh).toBe(2);
    expect(h.doc("tenant-a")!.record?.reason).toBe("refresh_unanswered");
  });

  it("resubmits a stable refresh token as often as needed", async () => {
    const h = await harness({ provider: { refreshTokens: "stable" } });
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    h.provider.refreshScript.push("drop", "drop", "drop", "drop", "drop");
    for (let i = 0; i < 5; i += 1) expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("provider_unavailable");
    expect((await h.handle("tenant-a").accessToken(a.expect)).accessToken).toMatch(/^at-/);
    expect(h.provider.calls.refresh).toBe(6);
    expect(h.doc("tenant-a")!.record?.state).toBe("live");
  });

  it("the stated residual: a rotated token whose response is lost costs a reconnect", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    h.provider.refreshScript.push("lost");
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("provider_unavailable");
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("needs_reconnect");
    expect(h.provider.calls.refresh).toBe(2);
    expect(h.doc("tenant-a")!.record?.reason).toBe("refresh_rejected");
  });

  it("an owner paused past its lease before sending does not send", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    let release!: () => void;
    const paused = new Promise<void>((resolve) => { release = resolve; });
    let calls = 0;
    h.gate.client = async () => {
      calls += 1;
      if (calls === 1) await paused;
    };
    const slow = h.handle("tenant-a").accessToken(a.expect);
    await new Promise((resolve) => setTimeout(resolve, 5));
    expect(h.doc("tenant-a")!.refresh?.phase).toBe("claimed");
    h.clock.t += LEASE + 1;
    const fast = await h.handle("tenant-a").accessToken(a.expect);
    expect(h.provider.calls.refresh).toBe(1);
    release();
    expect((await slow).accessToken).toBe(fast.accessToken);
    expect(h.provider.calls.refresh).toBe(1);
  });

  it("a superseded owner's late response is dropped (stable provider)", async () => {
    const h = await harness({ provider: { refreshTokens: "stable" } });
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    const release = h.provider.holdRefreshResponses();
    const slow = h.handle("tenant-a").accessToken(a.expect);
    await new Promise((resolve) => setTimeout(resolve, 5));
    expect(h.doc("tenant-a")!.refresh?.phase).toBe("sent");
    h.clock.t += LEASE + 1;
    const fastToken = await h.handle("tenant-a").accessToken(a.expect);
    expect(h.provider.calls.refresh).toBe(2);
    release();
    expect((await slow).accessToken).toBe(fastToken.accessToken);
    const stored = h.doc("tenant-a")!;
    expect(Object.keys(stored.credentials)).toEqual([fastToken.credentialId]);
    expect(stored.record?.credentialId).toBe(fastToken.credentialId);
    expect(stored.refresh).toBeNull();
  });

  it("an owner whose lease ran out while it was paused takes a fresh lease before sending", async () => {
    const h = await harness({ provider: { refreshTokens: "stable" } });
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    let unpause!: () => void;
    const paused = new Promise<void>((resolve) => { unpause = resolve; });
    let calls = 0;
    h.gate.client = async () => {
      calls += 1;
      if (calls === 1) await paused;
    };
    const slow = h.handle("tenant-a").accessToken(a.expect);
    await new Promise((resolve) => setTimeout(resolve, 5));
    h.clock.t += LEASE + 1;
    const release = h.provider.holdRefreshResponses();
    unpause();
    await new Promise((resolve) => setTimeout(resolve, 5));
    expect(h.provider.calls.refresh).toBe(1);
    // A second caller finds a lease that is still running, so it waits and does not submit.
    const second = h.handle("tenant-a").accessToken(a.expect);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(h.provider.calls.refresh).toBe(1);
    release();
    expect((await second).accessToken).toBe((await slow).accessToken);
    expect(h.provider.calls.refresh).toBe(1);
  });

  it("a reconnect while a refreshed token is being proved wins: the refresh does not publish", async () => {
    const h = await harness();
    const first = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    const release = h.provider.holdIdentify();
    const slow = h.handle("tenant-a").accessToken(first.expect);
    await new Promise((resolve) => setTimeout(resolve, 5));
    expect(h.doc("tenant-a")!.refresh?.phase).toBe("saved");
    const second = await h.connect("tenant-a", "acct-1");
    release();
    expect(await code(slow)).toBe("grant_changed");
    const stored = h.doc("tenant-a")!;
    expect(stored.record?.grantRevision).toBe(second.grantRevision);
    expect(Object.keys(stored.credentials)).toEqual([stored.record!.credentialId]);
    expect((await h.handle("tenant-a").accessToken(second.expect)).credentialId).toBe(stored.record!.credentialId);
  });

  it.each([
    [1, "live", 1],
    [2, "needs_reconnect", 2],
    [3, "live", 1],
    [4, "live", 1],
  ])("a process that dies after store write %i of a refresh restarts to %s with %i provider calls", async (writes, state, calls) => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    await h.make(dyingStore(writes)).forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").accessToken(a.expect).catch(() => undefined);
    const outcome = await code(h.handle("tenant-a").accessToken(a.expect));
    expect(h.doc("tenant-a")!.record?.state).toBe(state);
    expect(outcome).toBe(state === "live" ? "resolved" : "needs_reconnect");
    expect(h.provider.calls.refresh).toBe(calls);
    const stored = h.doc("tenant-a")!;
    expect(Object.keys(stored.credentials)).toEqual([stored.record!.credentialId]);
  });

  it("a reconnect during a refresh wins: the refresh's late token is dropped", async () => {
    const h = await harness({ provider: { refreshTokens: "stable" } });
    const first = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    const release = h.provider.holdRefreshResponses();
    const slow = h.handle("tenant-a").accessToken(first.expect);
    await new Promise((resolve) => setTimeout(resolve, 5));
    const second = await h.connect("tenant-a", "acct-1");
    release();
    expect(await code(slow)).toBe("grant_changed");
    const stored = h.doc("tenant-a")!;
    expect(Object.keys(stored.credentials)).toEqual([stored.record!.credentialId]);
    expect(stored.record?.grantRevision).toBe(second.grantRevision);
    expect((await h.handle("tenant-a").accessToken(second.expect)).credentialId).toBe(stored.record!.credentialId);
  });

  it("a disconnect during a refresh leaves no credential, and the late token is dropped", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    const release = h.provider.holdRefreshResponses();
    const slow = h.handle("tenant-a").accessToken(a.expect);
    await new Promise((resolve) => setTimeout(resolve, 5));
    expect((await h.handle("tenant-a").disconnect()).status).toBe("retired");
    release();
    expect(await code(slow)).toBe("revoked");
    expect(h.doc("tenant-a")!.credentials).toEqual({});
  });

  it("a provider without refresh tokens needs a reconnect once the token expires", async () => {
    const h = await harness({ provider: { refreshTokens: "none" } });
    const a = await h.connect("tenant-a", "acct-1");
    expect((await h.handle("tenant-a").accessToken(a.expect)).accessToken).toMatch(/^at-/);
    h.clock.t += HOUR + 1;
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("needs_reconnect");
    expect(h.doc("tenant-a")!.record?.reason).toBe("access_expired");
    expect(h.provider.calls.refresh).toBe(0);
  });

  it("refreshes a token of unknown expiry only after the configured age", async () => {
    const h = await harness({ provider: { expiresInSeconds: null } });
    const a = await h.connect("tenant-a", "acct-1", "conn-1", { expiresInSeconds: null });
    h.clock.t += 29 * 60_000;
    await h.handle("tenant-a").accessToken(a.expect);
    expect(h.provider.calls.refresh).toBe(0);
    h.clock.t += 2 * 60_000;
    await h.handle("tenant-a").accessToken(a.expect);
    expect(h.provider.calls.refresh).toBe(1);
  });
});

describe("custody", () => {
  it("does not open a ciphertext moved from another tenant's connection, or from another credential", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    await h.connect("tenant-b", "acct-2");
    const foreign = Object.values(h.doc("tenant-b")!.credentials)[0]!;
    const keyA = h.handle("tenant-a").key;
    h.store.tamper(keyA, (doc) => {
      const own = doc.credentials[doc.record!.credentialId!]!;
      own.accessToken = foreign.accessToken;
    });
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("seal_failed");
  });

  it("does not open an access token placed in the refresh token field", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.store.tamper(h.handle("tenant-a").key, (doc) => {
      const own = doc.credentials[doc.record!.credentialId!]!;
      own.refreshToken = own.accessToken;
    });
    h.clock.t += HOUR;
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("seal_failed");
    expect(h.provider.calls.refresh).toBe(0);
  });

  it("stores no plaintext token", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    await h.handle("tenant-a").accessToken(a.expect);
    const stored = JSON.stringify(h.store.dump());
    for (const token of h.provider.issued) expect(stored).not.toContain(token);
  });

  it("puts no token in any error it throws", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    const errors: unknown[] = [];
    const collect = (p: Promise<unknown>) => p.catch((error: unknown) => { errors.push(error); });
    h.clock.t += HOUR;
    h.provider.refreshScript.push("transient", "lost", "terminal");
    for (let i = 0; i < 4; i += 1) await collect(h.handle("tenant-a").accessToken(a.expect));
    await collect(h.handle("tenant-a").verify());
    await collect(h.handle("tenant-b").accessToken(a.expect));
    expect(errors.length).toBeGreaterThanOrEqual(4);
    for (const error of errors) {
      const text = `${String(error)} ${JSON.stringify(error)} ${String((error as Error).cause ?? "")} ${(error as Error).stack ?? ""}`;
      for (const token of h.provider.issued) expect(text).not.toContain(token);
      expect((error as Error).cause).toBeUndefined();
    }
  });

  it("seals with a wrapped data key per value when given a data key provider", async () => {
    const master = randomBytes(32);
    const wrap = aesGcmSealer({ keyProvider: () => master });
    const wrapBinding = { key: { tenantId: "kms", connectionId: "kms", provider: "kms", subject: { kind: "tenant" } as Subject }, credentialId: "dk", grantRevision: "dk", field: "access_token" as const };
    const generated: string[] = [];
    const sealer = aesGcmSealer({
      dataKeys: {
        async generate() {
          const key = randomBytes(32);
          const wrapped = await wrap.seal(key.toString("base64"), wrapBinding);
          generated.push(wrapped);
          return { key, wrapped };
        },
        async unwrap(wrapped) {
          return Buffer.from(await wrap.open(wrapped, wrapBinding), "base64");
        },
      },
    });
    const binding = { key: { tenantId: "t", connectionId: "c", provider: "p", subject: { kind: "tenant" } as Subject }, credentialId: "cred", grantRevision: "g", field: "access_token" as const };
    const one = await sealer.seal("secret-value", binding);
    const two = await sealer.seal("secret-value", binding);
    expect(generated).toHaveLength(2);
    expect(one).not.toBe(two);
    expect(await sealer.open(one, binding)).toBe("secret-value");
    await expect(sealer.open(one, { ...binding, key: { ...binding.key, tenantId: "other" } })).rejects.toThrow();
    await expect(sealer.open(one, { ...binding, field: "refresh_token" })).rejects.toThrow();
  });

  it("a process with no sealer can show health and disconnect but cannot get a token", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    const plain = h.make(undefined, false).forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1");
    expect((await plain.health())?.status).toBe("healthy");
    expect(await code(plain.accessToken(a.expect))).toBe("no_sealer");
    expect((await plain.disconnect()).status).toBe("retired");
  });
});

describe("verify, disconnect and health", () => {
  it("verify records a mismatch and stops serving", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.provider.identifyScript.push({ accountId: "acct-other" });
    expect(await h.handle("tenant-a").verify()).toBe("mismatch");
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("needs_reconnect");
    expect((await h.handle("tenant-a").health())?.status).toBe("needs_reconnect");
  });

  it("verify finding the token inactive refreshes on the next request, and never serves it unproved", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.provider.identifyScript.push("inactive");
    expect(await h.handle("tenant-a").verify()).toBe("inactive");
    expect((await h.handle("tenant-a").health())?.status).toBe("unverified");
    h.provider.refreshScript.push("transient");
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("provider_unavailable");
    const token = await h.handle("tenant-a").accessToken(a.expect);
    expect(h.provider.calls.refresh).toBe(2);
    expect(h.doc("tenant-a")!.record?.proof).toMatchObject({ result: "proved", credentialId: token.credentialId });
  });

  it("verify that cannot reach the provider changes nothing but the failure time", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += 1000;
    h.provider.identifyScript.push("unavailable");
    expect(await h.handle("tenant-a").verify()).toBe("unavailable");
    expect(h.doc("tenant-a")!.record).toMatchObject({ state: "live", proofFailedAt: h.clock.t });
    expect((await h.handle("tenant-a").health())?.status).toBe("unverified");
    expect((await h.handle("tenant-a").accessToken(a.expect)).accessToken).toMatch(/^at-/);
  });

  it("disconnect deletes every credential, is idempotent, and is final", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    expect(await h.handle("tenant-a").disconnect()).toEqual({ status: "retired", revocation: "unsupported" });
    expect(await h.handle("tenant-a").disconnect()).toEqual({ status: "already_retired", revocation: "unsupported" });
    const stored = h.doc("tenant-a")!;
    expect(stored.credentials).toEqual({});
    expect(stored.record?.credentialId).toBeNull();
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("revoked");
    expect(await code(h.handle("tenant-a").beginConnect({ actorId: "actor-1", redirectUri: "https://app.test/callback" }))).toBe("revoked");
    expect(await h.handle("tenant-a").health()).toMatchObject({ status: "disconnected", action: "none", providerGrant: "not_revoked" });
    // The account is free for a new connection.
    expect((await h.connect("tenant-b", "acct-1")).status).toBe("connected");
  });

  it("health reports limited only for a scope known to be missing", () => {
    const base: ConnectionView = {
      key: { tenantId: "t", connectionId: "c", provider: "p", subject: { kind: "tenant" } },
      state: "live", reason: null, accountId: "a", clientId: "c", grantRevision: "g", grantedScopes: ["read"],
      accessExpiresAt: null, proof: { result: "proved", at: 100, current: true }, proofFailedAt: null, stateSince: 1,
    };
    expect(connectionHealth(base, 200).status).toBe("healthy");
    expect(connectionHealth(base, 200, { requiredScopes: ["read", "write"] })).toMatchObject({ status: "limited", action: "reconnect" });
    expect(connectionHealth({ ...base, grantedScopes: null }, 200, { requiredScopes: ["write"] }).status).toBe("healthy");
    expect(connectionHealth(base, 200, { proofMaxAgeMs: 50 }).status).toBe("unverified");
    expect(connectionHealth({ ...base, proof: { result: "inactive", at: 100, current: true } }, 200).status).toBe("unverified");
    expect(connectionHealth({ ...base, proof: { result: "proved", at: 100, current: false } }, 200).status).toBe("unverified");
    expect(connectionHealth({ ...base, proofFailedAt: 150 }, 200).status).toBe("unverified");
  });
});

// Two providers written as configuration plus `identify`, to measure how small a strategy is.
// fixture-provider-start: acme-drive
const acmeDrive: ProviderStrategy = {
  provider: "acme-drive",
  oauth: { authorizeUrl: "https://drive.test/authorize", tokenUrl: "https://drive.test/token", scopes: ["files.read"], refreshTokens: "stable" },
  async identify({ accessToken, fetch, signal }) {
    const response = await fetch("https://drive.test/userinfo", { headers: { authorization: `Bearer ${accessToken}` }, signal });
    if (response.status === 401) return { active: false, accountId: null };
    if (!response.ok) throw new Error(`userinfo ${response.status}`);
    return { active: true, accountId: ((await response.json()) as { sub: string }).sub };
  },
};
// fixture-provider-end
// fixture-provider-start: acme-crm
const acmeCrm: ProviderStrategy = {
  provider: "acme-crm",
  oauth: { authorizeUrl: "https://crm.test/authorize", tokenUrl: "https://crm.test/token", scopes: ["contacts"], refreshTokens: { rotating: { maxUnanswered: 2 } }, extraAuthorizeParams: { access_type: "offline" } },
  async identify({ accessToken, fetch, signal }) {
    const response = await fetch("https://crm.test/userinfo", { headers: { authorization: `Bearer ${accessToken}` }, signal });
    if (response.status === 401) return { active: false, accountId: null };
    if (!response.ok) throw new Error(`userinfo ${response.status}`);
    return { active: true, accountId: ((await response.json()) as { sub: string }).sub };
  },
};
// fixture-provider-end

describe.each([
  [acmeDrive, "https://drive.test", false],
  [acmeCrm, "https://crm.test", true],
  ...([{ rotating: {} }, { rotating: { maxUnanswered: 1 } }, "none"] as const).map((refreshTokens) =>
    [{ ...acmeDrive, oauth: { ...acmeDrive.oauth, refreshTokens } }, "https://drive.test", refreshTokens !== "none"] as const),
])("a provider that is configuration plus identify: %o", (strategy, origin, rotate) => {
  const servers: ReturnType<typeof createFakeOAuthServer>[] = [];
  const cases = providerConformance(strategy, async () => {
    const server = createFakeOAuthServer({ origin, rotate });
    servers.push(server);
    const clock = { t: 1_700_000_000_000 };
    const store = createMemoryStore({ now: () => clock.t });
    const connections = createConnections({
      store,
      strategies: [strategy],
      hosts: { client: () => ({ clientId: "client-1", clientSecret: "client-secret" }) },
      stateKey: () => STATE_KEY,
      sealer: aesGcmSealer({ keyProvider: () => SEAL_KEY }),
      fetch: server.fetch,
      now: () => clock.t,
    });
    return {
      server,
      async connect(accountId) {
        const handle = connections.forTenant("tenant-a", { kind: "tenant" }).connection(strategy.provider, `conn-${accountId}`);
        const started = await handle.beginConnect({ actorId: "actor-1", redirectUri: "https://app.test/callback" });
        const result = await connections.completeConnect({
          state: new URL(started.authorizeUrl).searchParams.get("state")!,
          cookieValue: started.cookie.value,
          code: server.code(accountId),
          session: { tenantId: "tenant-a", subject: { kind: "tenant" }, actorId: "actor-1" },
          authorize: () => true,
        });
        if (result.status !== "connected") throw new Error(`connect rejected: ${result.reason}`);
        const expect = { grantRevision: result.grantRevision, accountId: result.accountId };
        return {
          accountId: result.accountId,
          accessToken: () => handle.accessToken(expect),
          advancePastExpiry: () => { clock.t += HOUR + 1; },
          state: async () => (await handle.load())?.state,
        };
      },
    };
  });
  it.each(cases.map((test) => [test.name, test] as const))("%s", async (_name, test) => {
    await test.run();
    for (const server of servers.splice(0)) expect(server.tokenStatus).toEqual([]);
  });
});

describe("revocation at the provider", () => {
  it("disconnect revokes the grant with the proved credential and keeps nothing", async () => {
    const h = await harness({ provider: { revoke: true } });
    const a = await h.connect("tenant-a", "acct-1");
    const token = await h.handle("tenant-a").accessToken(a.expect);
    expect(await h.handle("tenant-a").disconnect()).toEqual({ status: "retired", revocation: "done" });
    expect(h.provider.calls.revoke).toBe(1);
    const stored = h.doc("tenant-a")!;
    expect(stored.credentials).toEqual({});
    expect(stored.revocation).toMatchObject({ status: "done", credential: null });
    expect(await h.provider.strategy.identify({ accessToken: token.accessToken, client: { clientId: "c", clientSecret: "s" }, fetch, signal: AbortSignal.timeout(1000) })).toMatchObject({ active: false });
    expect(await h.handle("tenant-a").health()).toMatchObject({ status: "disconnected", providerGrant: "revoked" });
    expect(JSON.stringify(h.store.dump())).not.toContain(token.accessToken);
  });

  it("a provider outage leaves the revocation pending with one sealed credential, and serves no token", async () => {
    const h = await harness({ provider: { revoke: true } });
    const a = await h.connect("tenant-a", "acct-1");
    h.provider.revokeScript.push("transient", "drop");
    expect(await h.handle("tenant-a").disconnect()).toEqual({ status: "retired", revocation: "pending" });
    const stored = h.doc("tenant-a")!;
    expect(stored.credentials).toEqual({});
    expect(stored.revocation).toMatchObject({ status: "pending", attempts: 1 });
    expect(stored.revocation?.credential).not.toBeNull();
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("revoked");
    expect(await h.handle("tenant-a").health()).toMatchObject({ status: "disconnected", providerGrant: "revocation_pending" });
    expect(await h.handle("tenant-a").revoke()).toBe("pending");
    expect(await h.handle("tenant-a").revoke()).toBe("done");
    expect(h.provider.calls.revoke).toBe(3);
    expect(h.doc("tenant-a")!.revocation?.credential).toBeNull();
    expect(await h.handle("tenant-a").revoke()).toBe("done");
    expect(h.provider.calls.revoke).toBe(3);
  });

  it("a provider that rejects the revocation ends it as abandoned and the credential is deleted", async () => {
    const h = await harness({ provider: { revoke: true } });
    await h.connect("tenant-a", "acct-1");
    h.provider.revokeScript.push("terminal");
    expect(await h.handle("tenant-a").disconnect()).toEqual({ status: "retired", revocation: "abandoned" });
    expect(h.doc("tenant-a")!.revocation).toMatchObject({ status: "abandoned", reason: "rejected", credential: null });
    expect(await h.handle("tenant-a").health()).toMatchObject({ providerGrant: "not_revoked" });
  });

  it("gives up after the deadline without calling the provider, and deletes the credential", async () => {
    const h = await harness({ provider: { revoke: true } });
    await h.connect("tenant-a", "acct-1");
    h.provider.revokeScript.push("transient");
    await h.handle("tenant-a").disconnect();
    h.clock.t += DAY + 60_001;
    expect(await h.handle("tenant-a").revoke()).toBe("abandoned");
    expect(h.provider.calls.revoke).toBe(1);
    expect(h.doc("tenant-a")!.revocation).toMatchObject({ status: "abandoned", reason: "deadline", credential: null });
  });

  it("a process without a sealer disconnects; a process with one revokes later", async () => {
    const h = await harness({ provider: { revoke: true } });
    await h.connect("tenant-a", "acct-1");
    const plain = h.make(undefined, false).forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1");
    expect(await plain.disconnect()).toEqual({ status: "retired", revocation: "pending" });
    expect(h.provider.calls.revoke).toBe(0);
    expect(await code(plain.revoke())).toBe("no_sealer");
    expect(await h.handle("tenant-a").revoke()).toBe("done");
  });

  it("never revokes with an unproved credential: a refreshed candidate is deleted, not used", async () => {
    const h = await harness({ provider: { revoke: true } });
    const a = await h.connect("tenant-a", "acct-1");
    const current = h.doc("tenant-a")!.record!.credentialId;
    h.clock.t += HOUR;
    h.provider.identifyScript.push("unavailable");
    await h.handle("tenant-a").accessToken(a.expect).catch(() => undefined);
    expect(Object.keys(h.doc("tenant-a")!.credentials)).toHaveLength(2);
    h.provider.revokeScript.push("transient");
    await h.handle("tenant-a").disconnect();
    const stored = h.doc("tenant-a")!;
    expect(stored.credentials).toEqual({});
    expect(stored.revocation?.credential?.credentialId).toBe(current);
  });

  it("a connection whose token was found to be another account's is not used to revoke anything", async () => {
    const h = await harness({ provider: { revoke: true } });
    await h.connect("tenant-a", "acct-1");
    h.provider.identifyScript.push({ accountId: "acct-other" });
    await h.handle("tenant-a").verify();
    expect(await h.handle("tenant-a").disconnect()).toEqual({ status: "retired", revocation: "unsupported" });
    expect(h.provider.calls.revoke).toBe(0);
    expect(h.doc("tenant-a")!.revocation?.credential).toBeNull();
  });
});

describe("purge", () => {
  it("is refused until the connection is disconnected and its revocation has ended, then leaves a bare tombstone", async () => {
    const h = await harness({ provider: { revoke: true } });
    await h.connect("tenant-a", "acct-1");
    const purged: string[] = [];
    const purgeResources = async (key: ConnectionKey) => { purged.push(key.tenantId); };
    expect(await h.handle("tenant-b").purge({ purgeResources })).toEqual({ status: "refused", reason: "not_found" });
    expect(await h.handle("tenant-a").purge({ purgeResources })).toEqual({ status: "refused", reason: "not_disconnected" });
    h.provider.revokeScript.push("transient");
    await h.handle("tenant-a").disconnect();
    expect(await h.handle("tenant-a").purge({ purgeResources })).toEqual({ status: "refused", reason: "revocation_pending" });
    expect(purged).toEqual([]);
    await h.handle("tenant-a").revoke();
    expect(await h.handle("tenant-a").purge({ purgeResources })).toEqual({ status: "purged" });
    expect(await h.handle("tenant-a").purge({ purgeResources })).toEqual({ status: "already_purged" });
    expect(purged).toEqual(["tenant-a"]);
    const stored = h.doc("tenant-a")!;
    expect(stored).toMatchObject({ record: null, credentials: {}, connects: {}, hints: {}, cursor: null });
    expect(JSON.stringify(stored)).not.toContain("acct-1");
    expect(await h.handle("tenant-a").health()).toMatchObject({ status: "purged", action: "none" });
    expect(await code(h.handle("tenant-a").beginConnect({ actorId: "actor-1", redirectUri: "https://app.test/callback" }))).toBe("revoked");
  });

  it("a process that dies after deleting resources and before the tombstone repeats both safely", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    await h.handle("tenant-a").disconnect();
    let deletions = 0;
    const purgeResources = async () => { deletions += 1; };
    await h.make(dyingStore(0)).forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").purge({ purgeResources }).catch(() => undefined);
    const dying = h.make((inner) => ({ read: (key) => inner.read(key), write: async () => { throw new Error("process died"); } }));
    await dying.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").purge({ purgeResources }).catch(() => undefined);
    expect(deletions).toBe(1);
    expect(h.doc("tenant-a")!.purgedAt).toBeNull();
    expect(await h.handle("tenant-a").purge({ purgeResources })).toEqual({ status: "purged" });
    expect(deletions).toBe(2);
  });

  it("waits for a sync page that was in flight when the connection was disconnected", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", five(h));
    const { sink } = recordingSink();
    const release = h.provider.holdSecondPage();
    const run = h.handle("tenant-a").runSync({ sink });
    await tick();
    await h.handle("tenant-a").disconnect();
    const purgeResources = async () => undefined;
    expect(await h.handle("tenant-a").purge({ purgeResources })).toEqual({ status: "refused", reason: "run_in_flight" });
    release();
    expect(await run).toEqual({ status: "displaced" });
    // The lease was set by another instance's clock, so the quiet period lasts the lease plus the skew allowance.
    h.clock.t += RUN_LEASE + 1;
    expect(await h.handle("tenant-a").purge({ purgeResources })).toEqual({ status: "refused", reason: "run_in_flight" });
    h.clock.t += 60_000;
    expect(await h.handle("tenant-a").purge({ purgeResources })).toEqual({ status: "purged" });
  });
});

describe("sync runs", () => {
  it("writes each page before fetching the next, then moves the cursor to the newest resource", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    const resources = five(h);
    h.provider.addResources("acct-1", resources);
    const { sink, rows, calls } = recordingSink();
    const result = await h.handle("tenant-a").runSync({ sink });
    expect(result).toEqual({ status: "completed", complete: true, fetched: 5, written: 5, unchanged: 0, rejected: 0, deferred: 0, cursor: resources[4]!.occurredAt.toISOString() });
    expect(calls.map((c) => c.ids)).toEqual([["r5", "r4"], ["r3", "r2"], ["r1"]]);
    expect(calls[1]!.context).toMatchObject({ key: h.handle("tenant-a").key, accountId: "acct-1", pageIndex: 1 });
    expect(calls[0]!.context.fence.grantRevision).toBe(h.doc("tenant-a")!.record!.grantRevision);
    expect(rows.size).toBe(5);
    const stored = h.doc("tenant-a")!;
    expect(stored.run).toBeNull();
    expect(stored.lastRun).toMatchObject({ ok: true, fetched: 5, written: 5, failures: 0 });
    h.provider.addResources("acct-1", [{ externalId: "r6", occurredAt: at(h, -100) }]);
    expect(await h.handle("tenant-a").runSync({ sink })).toMatchObject({ status: "completed", fetched: 1, written: 1 });
  });

  it("uses the strategy's cursor when it gives one", async () => {
    const h = await harness({ provider: { ownsCursor: true } });
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", five(h));
    expect(await h.handle("tenant-a").runSync({ sink: recordingSink().sink })).toMatchObject({ status: "completed", cursor: "provider-cursor-5" });
    expect(h.doc("tenant-a")!.cursor).toBe("provider-cursor-5");
    const handle = h.handle("tenant-a");
    expect(await handle.runSync({ sink: recordingSink().sink })).toMatchObject({ fetched: 0, cursor: "provider-cursor-5" });
    h.provider.addResources("acct-1", [{ externalId: "next", occurredAt: at(h, 0) }]);
    expect(await handle.runSync({ sink: recordingSink().sink })).toMatchObject({ fetched: 1, cursor: "provider-cursor-6" });
  });

  it("keeps an opaque cursor verbatim on an empty run", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.strategy.fetchResources = async function* ({ cursor }) {
      if (cursor === null) yield { resources: five(h), cursor: "provider-cursor-5" };
    };
    const handle = h.make().forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1");
    const { sink } = recordingSink();
    await handle.runSync({ sink });
    expect(await handle.runSync({ sink })).toMatchObject({ fetched: 0, cursor: "provider-cursor-5" });
    expect(h.doc("tenant-a")!.cursor).toBe("provider-cursor-5");
  });

  it("an empty run keeps the prior cursor, and a first empty run records the run start", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    const first = await h.handle("tenant-a").runSync({ sink: recordingSink().sink });
    expect(first).toMatchObject({ status: "completed", fetched: 0, cursor: new Date(h.clock.t).toISOString() });
    h.clock.t += 1000;
    const second = await h.handle("tenant-a").runSync({ sink: recordingSink().sink });
    expect(second).toMatchObject({ cursor: (first as { cursor: string }).cursor });
  });

  it("asks the application before taking a lease", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    expect(await h.handle("tenant-a").runSync({ sink: recordingSink().sink, admit: () => false })).toEqual({ status: "not_admitted" });
    expect(h.provider.calls.fetch).toBe(0);
    expect(h.doc("tenant-a")!.generation).toBe(1);
  });

  it("refuses a second run while one holds the lease", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", five(h));
    const release = h.provider.holdSecondPage();
    const first = h.handle("tenant-a").runSync({ sink: recordingSink().sink });
    await tick();
    expect(await h.handle("tenant-a").runSync({ sink: recordingSink().sink })).toEqual({ status: "busy" });
    release();
    expect((await first).status).toBe("completed");
  });

  it("a run that lost its lease writes no further page and does not move the cursor", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", five(h));
    const slow = recordingSink();
    const release = h.provider.holdSecondPage();
    const first = h.handle("tenant-a").runSync({ sink: slow.sink });
    await tick();
    expect(slow.calls).toHaveLength(1);
    h.clock.t += RUN_LEASE + 1;
    const fast = recordingSink();
    const second = await h.handle("tenant-a").runSync({ sink: fast.sink });
    expect(second).toMatchObject({ status: "completed", fetched: 5 });
    release();
    expect(await first).toEqual({ status: "displaced" });
    expect(slow.calls).toHaveLength(1);
    expect(h.doc("tenant-a")!.cursor).toBe((second as { cursor: string }).cursor);
    expect(h.doc("tenant-a")!.lastRun?.ok).toBe(true);
  });

  it.each([
    ["a disconnect", async (h: Awaited<ReturnType<typeof harness>>) => { await h.handle("tenant-a").disconnect(); }],
    ["a reconnect", async (h: Awaited<ReturnType<typeof harness>>) => { await h.connect("tenant-a", "acct-1"); }],
  ])("%s during a run stops it before the next page", async (_name, interrupt) => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", five(h));
    const { sink, calls } = recordingSink();
    const release = h.provider.holdSecondPage();
    const run = h.handle("tenant-a").runSync({ sink });
    await tick();
    await interrupt(h);
    release();
    expect(await run).toEqual({ status: "displaced" });
    expect(calls).toHaveLength(1);
    expect(h.doc("tenant-a")!.cursor).toBeNull();
  });

  it("retries a failed fetch from the starting cursor inside the budget", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", five(h));
    const { sink, rows } = recordingSink();
    sink.fail = 1;
    h.provider.fetchScript.push("transient");
    const result = await h.handle("tenant-a").runSync({ sink, budget: { attempts: 3, backoffMs: 10 } });
    expect(result).toMatchObject({ status: "completed", fetched: 5 });
    expect(h.provider.calls.fetch).toBe(3);
    expect(rows.size).toBe(5);
  });

  it("records a failed run, leaves the cursor, and reports the connection as delayed until a run succeeds", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", five(h));
    await h.handle("tenant-a").runSync({ sink: recordingSink().sink });
    const cursor = h.doc("tenant-a")!.cursor;
    h.provider.fetchScript.push("terminal", "transient", "transient");
    expect(await h.handle("tenant-a").runSync({ sink: recordingSink().sink })).toEqual({ status: "failed", error: "fetch_rejected" });
    expect(h.provider.calls.fetch).toBe(2);
    expect(await h.handle("tenant-a").runSync({ sink: recordingSink().sink, budget: { attempts: 2, backoffMs: 10 } })).toEqual({ status: "failed", error: "fetch_failed" });
    const stored = h.doc("tenant-a")!;
    expect(stored.cursor).toBe(cursor);
    expect(stored.lastRun).toMatchObject({ ok: false, failures: 2, error: "fetch_failed" });
    expect(stored.record?.state).toBe("live");
    expect(await h.handle("tenant-a").health()).toMatchObject({ status: "delayed", action: "wait" });
    await h.handle("tenant-a").runSync({ sink: recordingSink().sink });
    expect((await h.handle("tenant-a").health())?.status).toBe("healthy");
  });

  it("does not move the cursor past a page the sink rejected or deferred", async () => {
    for (const field of ["reject", "defer"] as const) {
      const h = await harness();
      await h.connect("tenant-a", "acct-1");
      h.provider.addResources("acct-1", five(h));
      const { sink } = recordingSink();
      sink[field] = 1;
      expect(await h.handle("tenant-a").runSync({ sink })).toMatchObject({ status: "completed", complete: false, cursor: null });
      expect(h.doc("tenant-a")!.cursor).toBeNull();
    }
  });

  it("a run whose token refresh is rejected fails and records why", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    h.provider.refreshScript.push("terminal");
    expect(await h.handle("tenant-a").runSync({ sink: recordingSink().sink })).toEqual({ status: "failed", error: "needs_reconnect" });
    expect(h.doc("tenant-a")!).toMatchObject({ run: null, lastRun: { ok: false, error: "needs_reconnect" } });
    expect(h.provider.calls.fetch).toBe(0);
    expect(await code(h.handle("tenant-a").runSync({ sink: recordingSink().sink }))).toBe("needs_reconnect");
  });

  it("gives another tenant no run", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    expect(await code(h.handle("tenant-b").runSync({ sink: recordingSink().sink }))).toBe("not_connected");
    expect(h.provider.calls.fetch).toBe(0);
  });
});

describe("webhook intake", () => {
  const URL_A = "https://app.test/hooks/ep-a";
  function webhookHarness() {
    const routes = new Map<string, ConnectionKey[]>();
    const endpoints = new Map([
      ["ep-a", { provider: "fake", clientId: "client-1", secret: "secret-a" }],
      ["ep-b", { provider: "fake", clientId: "client-1", secret: "secret-b" }],
      ["ep-other-client", { provider: "fake", clientId: "client-2", secret: "secret-c" }],
    ]);
    const hosts: Partial<Hosts> = {
      endpoint: (id) => endpoints.get(id) ?? null,
      route: ({ endpointId, accountId }) => routes.get(`${endpointId}:${accountId}`) ?? [],
    };
    return { routes, hosts };
  }
  const delivery = (h: Awaited<ReturnType<typeof harness>>, overrides: Partial<Parameters<typeof h.provider.signWebhook>[0]> = {}) =>
    h.provider.signWebhook({ secret: "secret-a", url: URL_A, deliveryId: "d-1", signedAt: h.clock.t, events: [{ accountId: "acct-1", hint: "contact.changed" }], ...overrides });

  it("stamps a hint on the routed connection, and a completed run consumes it", async () => {
    const w = webhookHarness();
    const h = await harness({ hosts: w.hosts });
    await h.connect("tenant-a", "acct-1");
    w.routes.set("ep-a:acct-1", [h.handle("tenant-a").key]);
    expect(await h.connections.intake({ endpointId: "ep-a", request: delivery(h) })).toEqual({ status: "accepted", stamped: 1, duplicates: 0 });
    expect(await h.handle("tenant-a").hints()).toMatchObject([{ id: '["ep-a","d-1",0]', hint: "contact.changed" }]);
    expect((await h.handle("tenant-a").load())?.pendingHints).toBe(1);
    await h.handle("tenant-a").runSync({ sink: recordingSink().sink });
    expect(await h.handle("tenant-a").hints()).toEqual([]);
  });

  it.each(["endpoint", "route"])("retains the host receiver for %s lookup", async (method) => {
    const registry = webhookHarness();
    const hosts = {
      registry: registry.hosts,
      endpoint: method === "endpoint" ? function (this: { registry: Partial<Hosts> }, id: string) {
        return this.registry.endpoint!(id);
      } : registry.hosts.endpoint!,
      route: method === "route" ? function (this: { registry: Partial<Hosts> }, input: Parameters<NonNullable<Hosts["route"]>>[0]) {
        return this.registry.route!(input);
      } : registry.hosts.route!,
    };
    const h = await harness({ hosts });
    await h.connect("tenant-a", "acct-1");
    registry.routes.set("ep-a:acct-1", [h.handle("tenant-a").key]);
    expect(await h.connections.intake({ endpointId: "ep-a", request: delivery(h) })).toMatchObject({ status: "accepted", stamped: 1 });
    expect(await h.handle("tenant-a").hints()).toHaveLength(1);
  });

  it("rejects an unknown endpoint, a wrong secret, an altered body, another URL and a stale timestamp", async () => {
    const w = webhookHarness();
    const h = await harness({ hosts: w.hosts });
    await h.connect("tenant-a", "acct-1");
    w.routes.set("ep-a:acct-1", [h.handle("tenant-a").key]);
    w.routes.set("ep-b:acct-1", [h.handle("tenant-a").key]);
    const good = delivery(h);
    expect(await h.connections.intake({ endpointId: "nope", request: good })).toEqual({ status: "rejected", reason: "unknown_endpoint" });
    expect(await h.connections.intake({ endpointId: "ep-b", request: good })).toEqual({ status: "rejected", reason: "bad_signature" });
    const altered = { ...good, raw: new TextEncoder().encode(JSON.stringify({ events: [{ accountId: "acct-1", hint: "other" }] })) };
    expect(await h.connections.intake({ endpointId: "ep-a", request: altered })).toEqual({ status: "rejected", reason: "bad_signature" });
    expect(await h.connections.intake({ endpointId: "ep-a", request: { ...good, url: "https://app.test/hooks/ep-b" } })).toEqual({ status: "rejected", reason: "bad_signature" });
    expect(await h.connections.intake({ endpointId: "ep-a", request: delivery(h, { signedAt: h.clock.t - 6 * 60_000 }) })).toEqual({ status: "rejected", reason: "stale" });
    expect(await h.connections.intake({ endpointId: "ep-a", request: delivery(h, { signedAt: h.clock.t + 6 * 60_000 }) })).toEqual({ status: "rejected", reason: "stale" });
    expect(await h.handle("tenant-a").hints()).toEqual([]);
  });

  it("stamps a delivery once, including a provider retry signed later and one that arrives after the run consumed it", async () => {
    const w = webhookHarness();
    const h = await harness({ hosts: w.hosts });
    await h.connect("tenant-a", "acct-1");
    w.routes.set("ep-a:acct-1", [h.handle("tenant-a").key]);
    await h.connections.intake({ endpointId: "ep-a", request: delivery(h) });
    expect(await h.connections.intake({ endpointId: "ep-a", request: delivery(h) })).toEqual({ status: "accepted", stamped: 0, duplicates: 1 });
    h.clock.t += HOUR;
    expect(await h.connections.intake({ endpointId: "ep-a", request: delivery(h) })).toEqual({ status: "accepted", stamped: 0, duplicates: 1 });
    await h.handle("tenant-a").runSync({ sink: recordingSink().sink });
    h.clock.t += HOUR;
    expect(await h.connections.intake({ endpointId: "ep-a", request: delivery(h) })).toEqual({ status: "accepted", stamped: 0, duplicates: 1 });
    expect(await h.handle("tenant-a").hints()).toEqual([]);
  });

  it("does not stamp a connection the routing names wrongly: another account, another client, or disconnected", async () => {
    const w = webhookHarness();
    const h = await harness({ hosts: w.hosts });
    await h.connect("tenant-a", "acct-1");
    await h.connect("tenant-b", "acct-2");
    await h.connect("tenant-c", "acct-3");
    await h.handle("tenant-c").disconnect();
    // The application's routing wrongly sends acct-1 events to tenant B (which holds acct-2) and to a retired connection.
    w.routes.set("ep-a:acct-1", [h.handle("tenant-b").key, h.handle("tenant-c").key]);
    w.routes.set("ep-a:acct-3", [h.handle("tenant-c").key]);
    w.routes.set("ep-other-client:acct-1", [h.handle("tenant-a").key]);
    const before = JSON.stringify(h.store.dump());
    expect(await h.connections.intake({ endpointId: "ep-a", request: delivery(h) })).toEqual({ status: "accepted", stamped: 0, duplicates: 0 });
    expect(await h.connections.intake({ endpointId: "ep-a", request: delivery(h, { deliveryId: "d-3", events: [{ accountId: "acct-3", hint: "x" }] }) })).toEqual({ status: "accepted", stamped: 0, duplicates: 0 });
    const otherClient = h.provider.signWebhook({ secret: "secret-c", url: URL_A, deliveryId: "d-2", signedAt: h.clock.t, events: [{ accountId: "acct-1", hint: "x" }] });
    expect(await h.connections.intake({ endpointId: "ep-other-client", request: otherClient })).toEqual({ status: "accepted", stamped: 0, duplicates: 0 });
    expect(JSON.stringify(h.store.dump())).toBe(before);
  });

  it("a hint that arrives during a run stays pending for the next one", async () => {
    const w = webhookHarness();
    const h = await harness({ hosts: w.hosts });
    await h.connect("tenant-a", "acct-1");
    w.routes.set("ep-a:acct-1", [h.handle("tenant-a").key]);
    h.provider.addResources("acct-1", five(h));
    await h.connections.intake({ endpointId: "ep-a", request: delivery(h) });
    const release = h.provider.holdSecondPage();
    const run = h.handle("tenant-a").runSync({ sink: recordingSink().sink });
    await tick();
    await h.connections.intake({ endpointId: "ep-a", request: delivery(h, { deliveryId: "d-2" }) });
    release();
    expect((await run).status).toBe("completed");
    expect((await h.handle("tenant-a").hints()).map((hint) => hint.id)).toEqual(['["ep-a","d-2",0]']);
  });

  it("collapses hints past the pending limit into a resync marker and caps their length", async () => {
    const w = webhookHarness();
    const h = await harness({ hosts: w.hosts });
    await h.connect("tenant-a", "acct-1");
    w.routes.set("ep-a:acct-1", [h.handle("tenant-a").key]);
    const events = Array.from({ length: 102 }, (_, i) => ({ accountId: "acct-1", hint: i === 0 ? "x".repeat(1000) : `h${i}` }));
    expect(await h.connections.intake({ endpointId: "ep-a", request: delivery(h, { events }) })).toMatchObject({ stamped: 102 });
    const hints = await h.handle("tenant-a").hints();
    expect(hints[0]!.hint).toHaveLength(256);
    expect(hints).toHaveLength(101);
    expect(hints.slice(100)).toMatchObject([{ id: "resync", hint: "resync" }]);
  });

  it("needs the application's endpoint registration and routing", async () => {
    const h = await harness();
    expect(await code(h.connections.intake({ endpointId: "ep-a", request: delivery(h) }))).toBe("not_configured");
  });
});

describe("review findings", () => {
  const session = { tenantId: "tenant-a", subject: { kind: "tenant" } as Subject, actorId: "actor-1" };

  it("requires the grant and account a caller was admitted for", async () => {
    const h = await harness();
    const first = await h.connect("tenant-a", "acct-1");
    await h.connect("tenant-a", "acct-1");
    const handle = h.handle("tenant-a");
    type Expect = Parameters<typeof handle.accessToken>[0];
    expect(await code(handle.accessToken(undefined as unknown as Expect))).toBe("invalid_argument");
    expect(await code(handle.accessToken({} as Expect))).toBe("invalid_argument");
    expect(await code(handle.accessToken({ grantRevision: first.grantRevision } as Expect))).toBe("invalid_argument");
    expect(await code(handle.accessToken({ accountId: "acct-1", grantRevision: null } as unknown as Expect))).toBe("invalid_argument");
  });

  it("an interrupted refresh does not hand back a token that was found inactive meanwhile", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR - 4 * 60_000;
    const release = h.provider.holdRefreshResponses();
    h.provider.refreshScript.push("lost");
    const pending = h.handle("tenant-a").accessToken(a.expect);
    await tick();
    h.provider.identifyScript.push("inactive");
    expect(await h.handle("tenant-a").verify()).toBe("inactive");
    release();
    expect(await code(pending)).toBe("provider_unavailable");
  });

  it("an interrupted refresh does not hand back a token that expired while it waited", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR - 4 * 60_000;
    const release = h.provider.holdRefreshResponses();
    h.provider.refreshScript.push("lost");
    const pending = h.handle("tenant-a").accessToken(a.expect);
    await tick();
    h.clock.t += 5 * 60_000;
    release();
    expect(await code(pending)).toBe("provider_unavailable");
  });

  it("a proof outage on a refresh that a reconnect displaced does not hand back the old grant's token", async () => {
    const h = await harness();
    const first = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR - 4 * 60_000;
    const release = h.provider.holdIdentify();
    h.provider.identifyScript.push("unavailable");
    const pending = h.handle("tenant-a").accessToken(first.expect);
    await tick();
    await h.connect("tenant-a", "acct-1");
    release();
    expect(await code(pending)).toBe("grant_changed");
  });

  it("a process without a sealer consumes neither the callback nor a refresh lease", async () => {
    const h = await harness();
    const plain = h.make(undefined, false);
    const started = await h.begin("tenant-a");
    const input = { ...started, code: h.provider.code("acct-1"), session, authorize: () => true };
    expect(await code(plain.completeConnect(input))).toBe("no_sealer");
    expect(h.provider.calls.exchange).toBe(0);
    expect(h.store.dump()).toEqual({});
    const done = await h.connections.completeConnect(input);
    expect(done.status).toBe("connected");
    h.clock.t += HOUR;
    const handle = plain.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1");
    const expect_ = { grantRevision: (done as { grantRevision: string }).grantRevision, accountId: "acct-1" };
    expect(await code(handle.accessToken(expect_))).toBe("no_sealer");
    expect(await code(handle.verify())).toBe("no_sealer");
    expect(h.doc("tenant-a")!.refresh).toBeNull();
    expect(h.doc("tenant-a")!.generation).toBe(1);
  });

  it("proves the token it sealed, even if the strategy changes its answer object afterwards", async () => {
    const h = await harness();
    const other = await h.connect("tenant-b", "acct-2");
    const foreign = (await h.handle("tenant-b").accessToken(other.expect)).accessToken;
    const original = h.provider.strategy.exchangeCode!;
    h.provider.strategy.exchangeCode = async (ctx) => {
      const answer = await original(ctx);
      setTimeout(() => { answer.accessToken = foreign; }, 0);
      return answer;
    };
    const slow = h.make((inner) => ({ read: (key) => inner.read(key), write: async (...args) => { await tick(3); return inner.write(...args); } }));
    const started = await h.begin("tenant-a");
    const result = await slow.completeConnect({ ...started, code: h.provider.code("acct-1"), session, authorize: () => true });
    expect(result).toMatchObject({ status: "connected", accountId: "acct-1" });
    const served = await h.handle("tenant-a").accessToken({ grantRevision: (result as { grantRevision: string }).grantRevision, accountId: "acct-1" });
    expect(served.accessToken).not.toBe(foreign);
    expect(await h.provider.strategy.identify({ accessToken: served.accessToken, client: { clientId: "c", clientSecret: "s" }, fetch, signal: AbortSignal.timeout(1000) })).toMatchObject({ accountId: "acct-1" });
  });

  it("an earlier identity answer is not written after a later one", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    const release = h.provider.holdIdentify();
    const early = h.handle("tenant-a").verify();
    await tick();
    h.provider.identifyScript.push("inactive");
    expect(await h.handle("tenant-a").verify()).toBe("inactive");
    release();
    expect(await early).toBe("stale");
    expect(h.doc("tenant-a")!.record?.proof.result).toBe("inactive");
  });

  it("refuses a client other than the signed one before the code or a refresh token is sent", async () => {
    let clientId = "client-1";
    const h = await harness({ hosts: { client: () => ({ clientId, clientSecret: "s" }) } });
    const a = await h.connect("tenant-a", "acct-1");
    const started = await h.begin("tenant-a");
    clientId = "client-2";
    expect(await code(h.connections.completeConnect({ ...started, code: h.provider.code("acct-1"), session, authorize: () => true }))).toBe("not_configured");
    expect(h.provider.calls.exchange).toBe(1);
    h.clock.t += HOUR;
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("not_configured");
    expect(h.provider.calls.refresh).toBe(0);
    expect(h.doc("tenant-a")!.unanswered).toBeNull();
  });

  it("a sealer's own error text does not leave the module", async () => {
    const provider = createFakeProvider();
    const clock = { t: 1_700_000_000_000 };
    const leaky = { seal: async (plaintext: string) => { throw new Error(`cannot seal ${plaintext}`); }, open: async (sealed: string) => { throw new Error(`cannot open ${sealed}`); } };
    const connections = createConnections({ store: createMemoryStore({ now: () => clock.t }), strategies: [provider.strategy], hosts: { client: () => ({ clientId: "c", clientSecret: "s" }) }, stateKey: () => STATE_KEY, sealer: leaky, now: () => clock.t });
    const started = await connections.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").beginConnect({ actorId: "actor-1", redirectUri: "https://app.test/callback" });
    const error = await connections
      .completeConnect({ state: new URL(started.authorizeUrl).searchParams.get("state")!, cookieValue: started.cookie.value, code: provider.code("acct-1"), session, authorize: () => true })
      .then(() => null, (e: unknown) => e as Error);
    expect(error).toBeInstanceOf(ConnectionError);
    expect((error as ConnectionError).code).toBe("seal_failed");
    for (const token of provider.issued) expect(`${error} ${error?.stack} ${String(error?.cause)}`).not.toContain(token);
  });

  it("rejects configuration that would switch a limit off", () => {
    const make = (change: (strategy: ProviderStrategy) => ProviderStrategy, extra: Record<string, unknown> = {}) => () =>
      createConnections({ store: createMemoryStore(), strategies: [change(createFakeProvider().strategy)], hosts: { client: () => ({ clientId: "c", clientSecret: "s" }) }, stateKey: () => STATE_KEY, ...extra });
    for (const maxUnanswered of [Number.NaN, Number.POSITIVE_INFINITY, 0, -1, 1.5]) {
      expect(make((s) => ({ ...s, oauth: { ...s.oauth, refreshTokens: { rotating: { maxUnanswered } } } }))).toThrow(/invalid_strategy/);
    }
    expect(make((s) => ({ ...s, oauth: { ...s.oauth, tokenUrl: "http://provider.test/token" } }))).toThrow(/invalid_strategy/);
    expect(make((s) => ({ ...s, oauth: { ...s.oauth, authorizeUrl: "http://provider.test/authorize" } }))).toThrow(/invalid_strategy/);
    expect(make((s) => ({ ...s, oauth: { ...s.oauth, tokenUrl: "http://localhost:8080/token" } }))).not.toThrow();
    for (const option of ["expirySkewMs", "refreshLeaseMs", "stateLifetimeMs", "clockSkewMs"]) {
      expect(make((s) => s, { [option]: -1 })).toThrow(/invalid_argument/);
      expect(make((s) => s, { [option]: Number.NaN })).toThrow(/invalid_argument/);
    }
  });

  it("only exactly true from authorize allows a connect", async () => {
    const h = await harness();
    const started = await h.begin("tenant-a");
    const result = await h.connections.completeConnect({ ...started, code: h.provider.code("acct-1"), session, authorize: () => "yes" as unknown as boolean });
    expect(result).toEqual({ status: "rejected", reason: "not_authorized" });
  });

  it("rejects a state issued in the future", async () => {
    const h = await harness();
    h.clock.t += 10 * 60_000;
    const started = await h.begin("tenant-a");
    h.clock.t -= 10 * 60_000;
    expect(await h.connections.completeConnect({ ...started, code: h.provider.code("acct-1"), session, authorize: () => true })).toEqual({ status: "rejected", reason: "expired" });
  });

  it("the PKCE challenge is the SHA-256 of the verifier in the cookie", async () => {
    const h = await harness();
    const started = await h.begin("tenant-a");
    const verifier = started.cookieValue.split(".")[1]!;
    const { createHash } = await import("node:crypto");
    expect(started.url.searchParams.get("code_challenge")).toBe(createHash("sha256").update(verifier).digest("base64url"));
  });

  it("an instance whose clock runs ahead does not free a nonce another instance still accepts", async () => {
    const h = await harness();
    const first = await h.begin("tenant-a");
    h.clock.t += 9 * 60_000;
    const second = await h.begin("tenant-a");
    // The first callback is claimed, then its process dies before the exchange.
    await h.make(dyingStore(1)).completeConnect({ ...first, code: h.provider.code("acct-1"), session, authorize: () => true }).catch(() => undefined);
    // An instance one second past the first state's deadline handles the second callback, which fails its proof.
    h.clock.t += 60_000 + 1000;
    h.provider.identifyScript.push("unavailable");
    expect(await h.connections.completeConnect({ ...second, code: h.provider.code("acct-1"), session, authorize: () => true })).toEqual({ status: "rejected", reason: "retry_connect" });
    // An instance whose clock is 30 seconds behind replays the first callback.
    h.clock.t -= 31_000;
    expect(await h.connections.completeConnect({ ...first, code: h.provider.code("acct-1"), session, authorize: () => true })).toEqual({ status: "rejected", reason: "replayed" });
  });

  it("a claim that would commit after the signed deadline is refused by the store", async () => {
    const h = await harness();
    const started = await h.begin("tenant-a");
    // The process pauses between deciding and writing; the store's clock is past the deadline when the write arrives.
    const paused = h.make((inner) => ({
      read: (key) => inner.read(key),
      async write(key, doc, version, options) {
        if (options?.notAfter !== undefined) h.clock.t = options.notAfter + 1;
        return inner.write(key, doc, version, options);
      },
    }));
    expect(await paused.completeConnect({ ...started, code: h.provider.code("acct-1"), session, authorize: () => true })).toEqual({ status: "rejected", reason: "too_late" });
    expect(h.provider.calls.exchange).toBe(0);
  });

  it("a saved token that expired during a proof outage is refreshed from itself, not thrown away", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    const source = h.doc("tenant-a")!.record!.credentialId;
    h.clock.t += HOUR;
    h.provider.identifyScript.push("unavailable");
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("provider_unavailable");
    h.clock.t += 2 * HOUR;
    const token = await h.handle("tenant-a").accessToken(a.expect);
    expect(token.expiresAt).toBeGreaterThan(h.clock.t);
    expect(h.provider.calls.refresh).toBe(2);
    const stored = h.doc("tenant-a")!;
    expect(stored.record).toMatchObject({ state: "live", credentialId: token.credentialId });
    expect(Object.keys(stored.credentials)).toEqual([token.credentialId]);
    expect(token.credentialId).not.toBe(source);
  });

  it("a judgement about a refreshed token is not recorded against the served credential", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    const before = structuredClone(h.doc("tenant-a")!.record!.proof);
    h.clock.t += HOUR;
    h.provider.identifyScript.push({ accountId: "acct-other" });
    await h.handle("tenant-a").accessToken(a.expect).catch(() => undefined);
    expect(h.doc("tenant-a")!.record).toMatchObject({ state: "needs_reconnect", proof: before });
  });
});

describe("the default RFC 6749 transport", () => {
  async function httpHarness(rotate = true) {
    const server = createFakeOAuthServer({ origin: "https://crm.test", rotate });
    const clock = { t: 1_700_000_000_000 };
    const store = createMemoryStore({ now: () => clock.t });
    const connections = createConnections({ store, strategies: [acmeCrm], hosts: { client: () => ({ clientId: "client-1", clientSecret: "client-secret" }) }, stateKey: () => STATE_KEY, sealer: aesGcmSealer({ keyProvider: () => SEAL_KEY }), fetch: server.fetch, now: () => clock.t });
    const handle = connections.forTenant("tenant-a", { kind: "tenant" }).connection("acme-crm", "conn-1");
    const started = await handle.beginConnect({ actorId: "actor-1", redirectUri: "https://app.test/callback" });
    const result = await connections.completeConnect({ state: new URL(started.authorizeUrl).searchParams.get("state")!, cookieValue: started.cookie.value, code: server.code("acct-1"), session: { tenantId: "tenant-a", subject: { kind: "tenant" }, actorId: "actor-1" }, authorize: () => true });
    if (result.status !== "connected") throw new Error(result.reason);
    const doc = () => Object.values(store.dump())[0]!;
    return { server, clock, handle, expect: { grantRevision: result.grantRevision, accountId: result.accountId }, doc };
  }

  it("never follows a redirect with credentials, and sends the signed redirect URI", async () => {
    const h = await httpHarness();
    h.clock.t += HOUR;
    await h.handle.accessToken(h.expect);
    expect(h.server.redirectModes).toEqual(["error", "error"]);
    expect(h.server.redirectUris).toEqual(["https://app.test/callback"]);
  });

  it("an unreadable success answer counts as unanswered: the grant may have been used", async () => {
    const h = await httpHarness();
    h.clock.t += HOUR;
    h.server.nextSuccess.push("truncated");
    expect(await code(h.handle.accessToken(h.expect))).toBe("provider_unavailable");
    expect(h.doc().unanswered?.count).toBe(1);
    expect(h.doc().record?.state).toBe("live");
  });

  it("keeps an explicit null refresh token as none", async () => {
    const h = await httpHarness(false);
    h.clock.t += HOUR;
    h.server.nextSuccess.push("null_refresh");
    const token = await h.handle.accessToken(h.expect);
    expect(h.doc().credentials[token.credentialId]?.refreshToken).toBeNull();
  });

  it("keeps only an RFC 6749 error code from a provider's error answer", () => {
    expect(new OAuthTokenError(400, "invalid_grant").oauthError).toBe("invalid_grant");
    const hostile = new OAuthTokenError(400, "token at-123 leaked <script>");
    expect(hostile.oauthError).toBeNull();
    expect(hostile.message).not.toContain("at-123");
  });
});

describe("the seal binding", () => {
  const binding = { key: { tenantId: "t", connectionId: "c", provider: "p", subject: { kind: "user", userId: "u" } as Subject }, credentialId: "cred", grantRevision: "g", field: "access_token" as const };
  it.each([
    ["tenant", { ...binding, key: { ...binding.key, tenantId: "t2" } }],
    ["connection", { ...binding, key: { ...binding.key, connectionId: "c2" } }],
    ["provider", { ...binding, key: { ...binding.key, provider: "p2" } }],
    ["user", { ...binding, key: { ...binding.key, subject: { kind: "user", userId: "u2" } as Subject } }],
    ["subject kind", { ...binding, key: { ...binding.key, subject: { kind: "tenant" } as Subject } }],
    ["credential", { ...binding, credentialId: "cred2" }],
    ["grant", { ...binding, grantRevision: "g2" }],
    ["field", { ...binding, field: "refresh_token" as const }],
  ])("a ciphertext does not open under another %s", async (_name, other) => {
    const sealer = aesGcmSealer({ keyProvider: () => SEAL_KEY });
    const sealed = await sealer.seal("secret-value", binding);
    expect(await sealer.open(sealed, binding)).toBe("secret-value");
    await expect(sealer.open(sealed, other)).rejects.toThrow();
  });
});

describe("run leases under contention", () => {
  it("a run that lost its lease to a run still in progress writes nothing more", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", five(h));
    const slow = recordingSink();
    const releaseFirst = h.provider.holdSecondPage();
    const first = h.handle("tenant-a").runSync({ sink: slow.sink });
    await tick();
    h.clock.t += RUN_LEASE + 1;
    const releaseSecond = h.provider.holdSecondPage();
    const second = h.handle("tenant-a").runSync({ sink: recordingSink().sink });
    await tick();
    releaseFirst();
    expect(await first).toEqual({ status: "displaced" });
    expect(slow.calls).toHaveLength(1);
    expect(h.doc("tenant-a")!.run).not.toBeNull();
    releaseSecond();
    expect((await second).status).toBe("completed");
  });

  it("a run that lost its lease while its sink was writing does not complete or move the cursor", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", [{ externalId: "only", occurredAt: at(h, -1000) }]);
    let releaseSink!: () => void;
    const gate = new Promise<void>((resolve) => { releaseSink = resolve; });
    const slowSink: ResourceSink = { write: async (resources) => { await gate; return { written: resources.length }; } };
    const first = h.handle("tenant-a").runSync({ sink: slowSink });
    await tick();
    h.clock.t += RUN_LEASE + 1;
    h.provider.addResources("acct-1", [{ externalId: "b", occurredAt: at(h, -900) }, { externalId: "c", occurredAt: at(h, -800) }, { externalId: "d", occurredAt: at(h, -700) }]);
    const releaseSecond = h.provider.holdSecondPage();
    const second = h.handle("tenant-a").runSync({ sink: recordingSink().sink });
    await tick();
    releaseSink();
    expect(await first).toEqual({ status: "displaced" });
    expect(h.doc("tenant-a")!.run).not.toBeNull();
    expect(h.doc("tenant-a")!.cursor).toBeNull();
    releaseSecond();
    expect((await second).status).toBe("completed");
  });
});

describe("provider conformance catches a strategy that does not identify", () => {
  it("fails a strategy that reports one fixed account for every token", async () => {
    const fixed: ProviderStrategy = { ...acmeDrive, provider: "fixed", identify: async () => ({ active: true, accountId: "account-1" }) };
    const server = createFakeOAuthServer({ origin: "https://drive.test" });
    const clock = { t: 1_700_000_000_000 };
    const connections = createConnections({ store: createMemoryStore({ now: () => clock.t, accountRule: "shared" }), strategies: [fixed], hosts: { client: () => ({ clientId: "client-1", clientSecret: "client-secret" }) }, stateKey: () => STATE_KEY, sealer: aesGcmSealer({ keyProvider: () => SEAL_KEY }), fetch: server.fetch, now: () => clock.t });
    const cases = providerConformance(fixed, async () => ({
      server,
      async connect(accountId) {
        const handle = connections.forTenant("tenant-a", { kind: "tenant" }).connection("fixed", `conn-${accountId}`);
        const started = await handle.beginConnect({ actorId: "actor-1", redirectUri: "https://app.test/callback" });
        const result = await connections.completeConnect({ state: new URL(started.authorizeUrl).searchParams.get("state")!, cookieValue: started.cookie.value, code: server.code(accountId), session: { tenantId: "tenant-a", subject: { kind: "tenant" }, actorId: "actor-1" }, authorize: () => true });
        if (result.status !== "connected") throw new Error(result.reason);
        return { accountId: result.accountId, accessToken: () => handle.accessToken({ grantRevision: result.grantRevision, accountId: result.accountId }), advancePastExpiry: () => { clock.t += HOUR + 1; }, state: async () => (await handle.load())?.state };
      },
    }));
    await expect(cases[0]!.run()).rejects.toThrow(/account-2 was bound to account-1/);
  });
});

describe("designed around: a refreshed token is not lost to a sealer or store error", () => {
  it("saves the new token on a second try when the store fails once after the provider answered", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    let writes = 0;
    const flaky = h.make((inner) => ({
      read: (key) => inner.read(key),
      async write(key, doc, version, options) {
        writes += 1;
        // Writes: 1 begin, 2 mark sent, 3 save the new credential.
        if (writes === 3) throw new Error("store unavailable");
        return inner.write(key, doc, version, options);
      },
    }));
    const token = await flaky.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").accessToken(a.expect);
    expect(h.provider.calls.refresh).toBe(1);
    expect(h.doc("tenant-a")!.record).toMatchObject({ state: "live", credentialId: token.credentialId });
    expect(Object.keys(h.doc("tenant-a")!.credentials)).toEqual([token.credentialId]);
  });

  it("seals the new token on a second try when the sealer fails once after the provider answered", async () => {
    const real = aesGcmSealer({ keyProvider: () => SEAL_KEY });
    let seals = 0;
    let failAt = -1;
    const flaky: Sealer = {
      async seal(plaintext, binding) {
        seals += 1;
        if (seals === failAt) throw new Error("key service unavailable");
        return real.seal(plaintext, binding);
      },
      open: (sealed, binding) => real.open(sealed, binding),
    };
    const h = await harness({ sealer: flaky });
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    failAt = seals + 1;
    const token = await h.handle("tenant-a").accessToken(a.expect);
    expect(h.provider.calls.refresh).toBe(1);
    expect(h.doc("tenant-a")!.record).toMatchObject({ state: "live", credentialId: token.credentialId });
  });
});

describe("designed around: sinks fence themselves with the run generation", () => {
  it("the reference sink passes sink conformance", async () => {
    for (const test of sinkConformance(async () => {
      const memory = createMemorySink();
      return { ...memory, count: (key) => memory.ids(key).length };
    })) await test.run();
  });

  it.each([
    ["ignores the generation", (memory: ReturnType<typeof createMemorySink>) => ({ ...memory, sink: { write: (resources, context) => memory.sink.write(resources, { ...context, fence: { ...context.fence, generation: Number.MAX_SAFE_INTEGER } }) } as ResourceSink })],
    ["forgets the generation at purge", (memory: ReturnType<typeof createMemorySink>) => ({ ...memory, purgeResources: (key: ConnectionKey) => memory.purgeResources(key, { generation: Number.NEGATIVE_INFINITY }) })],
    ["is not idempotent", (memory: ReturnType<typeof createMemorySink>) => ({ ...memory, sink: { write: async (resources, context) => ({ ...(await memory.sink.write(resources, context)), written: resources.length }) } as ResourceSink })],
    ["shares one generation across tenants", (memory: ReturnType<typeof createMemorySink>) => { let top = -1; return { ...memory, sink: { write: async (resources, context) => { if (context.fence.generation < top) return { written: 0, fenced: true }; top = context.fence.generation; return memory.sink.write(resources, context); } } as ResourceSink }; }],
  ])("sink conformance fails a sink that %s", async (_name, breakIt) => {
    const outcomes = await Promise.all(
      sinkConformance(async () => {
        const memory = createMemorySink();
        return { ...breakIt(memory), count: (key: ConnectionKey) => memory.ids(key).length };
      }).map((test) => test.run().then(() => "pass", () => "fail")),
    );
    expect(outcomes).toContain("fail");
  });

  it("a page a displaced run delivers late is refused by the sink, and the run reports displaced", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", [{ externalId: "old-run", occurredAt: at(h, -1000) }]);
    const memory = createMemorySink();
    let release!: () => void;
    const gate = new Promise<void>((resolve) => { release = resolve; });
    const lateSink: ResourceSink = { write: async (resources, context) => { await gate; return memory.sink.write(resources, context); } };
    const first = h.handle("tenant-a").runSync({ sink: lateSink });
    await tick();
    h.clock.t += RUN_LEASE + 1;
    h.provider.addResources("acct-1", [{ externalId: "new-run", occurredAt: at(h, -500) }]);
    const second = await h.handle("tenant-a").runSync({ sink: { write: (resources, context) => memory.sink.write(resources.filter((r) => r.externalId === "new-run"), context) } });
    expect(second.status).toBe("completed");
    release();
    expect(await first).toEqual({ status: "displaced" });
    expect(memory.ids(h.handle("tenant-a").key)).toEqual(["new-run"]);
  });

  it("a page still in flight when the connection is purged is refused afterwards", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", [{ externalId: "late", occurredAt: at(h, -1000) }]);
    const memory = createMemorySink();
    let release!: () => void;
    const gate = new Promise<void>((resolve) => { release = resolve; });
    const lateSink: ResourceSink = { write: async (resources, context) => { await gate; return memory.sink.write(resources, context); } };
    const run = h.handle("tenant-a").runSync({ sink: lateSink });
    await tick();
    await h.handle("tenant-a").disconnect();
    h.clock.t += RUN_LEASE + 60_000 + 1;
    expect(await h.handle("tenant-a").purge({ purgeResources: memory.purgeResources })).toEqual({ status: "purged" });
    release();
    expect(await run).toEqual({ status: "displaced" });
    expect(memory.ids(h.handle("tenant-a").key)).toEqual([]);
  });

  it("the purge generation is higher than any run's", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", five(h));
    const { sink, calls } = recordingSink();
    await h.handle("tenant-a").runSync({ sink });
    await h.handle("tenant-a").disconnect();
    let purgeGeneration = -1;
    await h.handle("tenant-a").purge({ purgeResources: async (_key, fence) => { purgeGeneration = fence.generation; } });
    expect(purgeGeneration).toBeGreaterThan(calls[0]!.context.fence.generation);
  });
});

describe("designed around: revocation finishes without the application scheduling it", () => {
  it("disconnect retries the provider before returning", async () => {
    const h = await harness({ provider: { revoke: true }, revocationAttempts: 3 });
    await h.connect("tenant-a", "acct-1");
    h.provider.revokeScript.push("transient", "drop");
    expect(await h.handle("tenant-a").disconnect()).toEqual({ status: "retired", revocation: "done" });
    expect(h.provider.calls.revoke).toBe(3);
    expect(h.scheduled).toEqual([]);
  });

  it("a revocation still pending is retried from the same process with a growing delay until it ends", async () => {
    const h = await harness({ provider: { revoke: true } });
    await h.connect("tenant-a", "acct-1");
    h.provider.revokeScript.push("transient", "transient", "transient");
    expect(await h.handle("tenant-a").disconnect()).toEqual({ status: "retired", revocation: "pending" });
    expect(h.scheduled.map((s) => s.delayMs)).toEqual([60_000]);
    h.scheduled[0]!.task();
    await tick();
    h.scheduled[1]!.task();
    await tick();
    h.scheduled[2]!.task();
    await tick();
    expect(h.scheduled.map((s) => s.delayMs)).toEqual([60_000, 120_000, 240_000]);
    expect(h.doc("tenant-a")!.revocation).toMatchObject({ status: "done", credential: null });
    expect(h.provider.calls.revoke).toBe(4);
  });

  it("the first touch after the deadline deletes the kept credential, in a process with no sealer", async () => {
    const h = await harness({ provider: { revoke: true } });
    await h.connect("tenant-a", "acct-1");
    h.provider.revokeScript.push("transient");
    await h.handle("tenant-a").disconnect();
    expect(h.doc("tenant-a")!.revocation?.credential).not.toBeNull();
    const plain = h.make(undefined, false).forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1");
    h.clock.t += DAY - 1000;
    expect((await plain.load())?.revocation).toBe("pending");
    h.clock.t += 62_000;
    expect((await plain.load())?.revocation).toBe("abandoned");
    expect(h.doc("tenant-a")!.revocation).toMatchObject({ status: "abandoned", reason: "deadline", credential: null });
    expect(h.provider.calls.revoke).toBe(1);
  });

  it("purge after the deadline does not wait for a revocation nobody finished", async () => {
    const h = await harness({ provider: { revoke: true } });
    await h.connect("tenant-a", "acct-1");
    h.provider.revokeScript.push("transient");
    await h.handle("tenant-a").disconnect();
    h.clock.t += DAY + 60_001;
    expect(await h.make(undefined, false).forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").purge({ purgeResources: async () => undefined })).toEqual({ status: "purged" });
    expect(h.doc("tenant-a")!.revocation?.credential).toBeNull();
  });
});

describe("second review findings", () => {
  const session = { tenantId: "tenant-a", subject: { kind: "tenant" } as Subject, actorId: "actor-1" };
  const URL_A = "https://app.test/hooks/ep-a";

  it("webhook authentication and routing use one endpoint, registration and delivery, read once", async () => {
    const routed: { endpointId: string; clientId: string; accountId: string }[] = [];
    const registration = { provider: "fake", clientId: "client-1", secret: "secret-a" };
    const holder: { h?: Awaited<ReturnType<typeof harness>> } = {};
    const h = await harness({
      hosts: {
        endpoint: (id) => (id === "ep-a" ? registration : null),
        route: (input) => {
          routed.push({ endpointId: input.endpointId, clientId: input.clientId, accountId: input.accountId });
          registration.clientId = "client-2";
          return [holder.h!.handle("tenant-a").key];
        },
      },
    });
    holder.h = h;
    await h.connect("tenant-a", "acct-1");
    const request = h.provider.signWebhook({ secret: "secret-a", url: URL_A, deliveryId: "d-1", signedAt: h.clock.t, events: [{ accountId: "acct-1", hint: "one" }, { accountId: "acct-1", hint: "two" }] });
    let reads = 0;
    const input = { get endpointId() { reads += 1; return reads === 1 ? "ep-a" : "ep-b"; }, request };
    expect(await h.connections.intake(input)).toEqual({ status: "accepted", stamped: 2, duplicates: 0 });
    expect(reads).toBe(1);
    expect(routed).toEqual([{ endpointId: "ep-a", clientId: "client-1", accountId: "acct-1" }, { endpointId: "ep-a", clientId: "client-1", accountId: "acct-1" }]);
  });

  it("revokes with the proved access token only, unless the provider guarantees the refresh token is of the same grant", async () => {
    const plain = await harness({ provider: { revoke: true } });
    await plain.connect("tenant-a", "acct-1");
    await plain.handle("tenant-a").disconnect();
    expect(plain.provider.revokedWith).toHaveLength(1);
    expect(plain.provider.revokedWith[0]!.refreshToken).toBeNull();

    const sameGrant = await harness({ provider: { revoke: true, refreshTokenSameGrant: true } });
    await sameGrant.connect("tenant-a", "acct-1");
    await sameGrant.handle("tenant-a").disconnect();
    expect(sameGrant.provider.revokedWith[0]!.refreshToken).toMatch(/^rt-/);
  });

  it("the kept credential holds no refresh token unless the provider gives that guarantee", async () => {
    const h = await harness({ provider: { revoke: true } });
    await h.connect("tenant-a", "acct-1");
    h.provider.revokeScript.push("transient");
    await h.handle("tenant-a").disconnect();
    expect(h.doc("tenant-a")!.revocation?.credential).toMatchObject({ refreshToken: null });
  });

  it("store conformance fails a store that applies the account rule on create only", async () => {
    const insertOnly = (): ConnectionStore => {
      const inner = createMemoryStore();
      return { read: (k) => inner.read(k), write: (k, d, v, o) => inner.write(k, d, v, v === null ? o : o?.notAfter !== undefined ? { notAfter: o.notAfter } : undefined) };
    };
    const results = await Promise.all(storeConformance(insertOnly, { accountRule: "exclusive" }).map((test) => test.run().then(() => null, () => test.name)));
    expect(results.filter(Boolean)).toEqual([
      "applies the exclusive account rule when the binding write updates an existing document",
      "two existing connections binding one account at once: exactly one is stored as holder",
    ]);
  });

  it("a page the sink did not fully account for leaves the cursor and the hints, and says so", async () => {
    const w = { routes: new Map<string, ConnectionKey[]>() };
    const h = await harness({ hosts: { endpoint: () => ({ provider: "fake", clientId: "client-1", secret: "secret-a" }), route: ({ accountId }) => w.routes.get(accountId) ?? [] } });
    await h.connect("tenant-a", "acct-1");
    w.routes.set("acct-1", [h.handle("tenant-a").key]);
    await h.connections.intake({ endpointId: "ep-a", request: h.provider.signWebhook({ secret: "secret-a", url: URL_A, deliveryId: "d-1", signedAt: h.clock.t, events: [{ accountId: "acct-1", hint: "x" }] }) });
    h.provider.addResources("acct-1", [{ externalId: "a", occurredAt: at(h, -2000) }, { externalId: "b", occurredAt: at(h, -1000) }]);
    const result = await h.handle("tenant-a").runSync({ sink: { write: async () => ({ written: 1 }) } });
    expect(result).toMatchObject({ status: "completed", complete: false, cursor: null });
    expect((await h.handle("tenant-a").load())?.cursor).toBeNull();
    expect(await h.handle("tenant-a").hints()).toHaveLength(1);
  });

  it("a run whose lease ran out while its last page was being written does not complete, with no successor", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", [{ externalId: "only", occurredAt: at(h, -1000) }]);
    let release!: () => void;
    const gate = new Promise<void>((resolve) => { release = resolve; });
    const run = h.handle("tenant-a").runSync({ sink: { write: async (resources) => { await gate; return { written: resources.length }; } } });
    await tick();
    h.clock.t += RUN_LEASE + 1;
    release();
    expect(await run).toEqual({ status: "displaced" });
    expect(h.doc("tenant-a")!.cursor).toBeNull();
    expect(h.doc("tenant-a")!.lastRun).toBeNull();
  });

  it("a run whose lease ran out between pages does not renew it, with no successor", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", five(h));
    const { sink, calls } = recordingSink();
    const release = h.provider.holdSecondPage();
    const run = h.handle("tenant-a").runSync({ sink });
    await tick();
    h.clock.t += RUN_LEASE + 1;
    release();
    expect(await run).toEqual({ status: "displaced" });
    expect(calls).toHaveLength(1);
  });

  it("a run that loses its lease just before its token refresh does not submit the refresh token", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    let writes = 0;
    const racing = h.make((inner) => ({
      read: (key) => inner.read(key),
      async write(key, doc, version, options) {
        writes += 1;
        // Writes: 1 run begin, 2 lease renewal, 3 the refresh's own begin.
        if (writes === 3) h.clock.t += RUN_LEASE + 1;
        return inner.write(key, doc, version, options);
      },
    }));
    expect(await racing.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").runSync({ sink: recordingSink().sink })).toEqual({ status: "displaced" });
    expect(h.provider.calls.refresh).toBe(0);
    expect(h.doc("tenant-a")!.refresh).toBeNull();
  });

  it("refuses a budget that is not a bound, and stops at a page boundary once the deadline has passed", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    const sink = recordingSink().sink;
    for (const budget of [{ attempts: Number.POSITIVE_INFINITY }, { attempts: 0 }, { attempts: 1.5 }, { deadlineMs: Number.POSITIVE_INFINITY }, { deadlineMs: -1 }, { backoffMs: Number.NaN }]) {
      expect(await code(h.handle("tenant-a").runSync({ sink, budget }))).toBe("invalid_argument");
    }
    h.provider.addResources("acct-1", five(h));
    const recorded = recordingSink();
    const release = h.provider.holdSecondPage();
    const run = h.handle("tenant-a").runSync({ sink: recorded.sink, budget: { deadlineMs: 60_000, attempts: 1 } });
    await tick();
    h.clock.t += 60_001;
    release();
    expect(await run).toEqual({ status: "failed", error: "deadline" });
    expect(recorded.calls).toHaveLength(1);
    expect(h.doc("tenant-a")!.cursor).toBeNull();
  });

  it("a provider that keeps yielding empty pages does not keep a disconnected run going", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    let pages = 0;
    h.provider.strategy.fetchResources = async function* () {
      for (;;) {
        pages += 1;
        await tick(1);
        yield { resources: [] };
      }
    };
    // Strategies are captured when the runtime is built, so the replacement needs a new one.
    const run = h.make().forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").runSync({ sink: recordingSink().sink });
    await tick(10);
    await h.handle("tenant-a").disconnect();
    expect(await run).toEqual({ status: "displaced" });
    expect(pages).toBeGreaterThan(1);
  });

  it("a later identity check wins whichever answer arrives first", async () => {
    // The earlier check answers first with "active"; the later one then answers "inactive" and is recorded.
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    const releaseEarly = h.provider.holdIdentify();
    const early = h.handle("tenant-a").verify();
    await tick();
    const releaseLate = h.provider.holdIdentify();
    h.provider.identifyScript.push("inactive");
    const late = h.handle("tenant-a").verify();
    await tick();
    releaseEarly();
    expect(await early).toBe("proved");
    releaseLate();
    expect(await late).toBe("inactive");
    expect(h.doc("tenant-a")!.record?.proof.result).toBe("inactive");
  });

  it("a later check that could not get an answer is not masked by an earlier one that did", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.clock.t += 1000;
    const releaseEarly = h.provider.holdIdentify();
    const early = h.handle("tenant-a").verify();
    await tick();
    h.provider.identifyScript.push("unavailable");
    expect(await h.handle("tenant-a").verify()).toBe("unavailable");
    releaseEarly();
    expect(await early).toBe("stale");
    expect((await h.handle("tenant-a").health())?.status).toBe("unverified");
  });

  it("an outage while proving a refreshed token is not recorded against the served credential", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR - 4 * 60_000;
    h.provider.identifyScript.push("unavailable");
    await h.handle("tenant-a").accessToken(a.expect);
    expect(h.doc("tenant-a")!.record?.proofFailedAt).toBeNull();
    expect(h.doc("tenant-a")!.refresh?.phase).toBe("saved");
  });

  it("pending hints outlive the dedupe receipts, and a receipt lasts the retry horizon plus the clock skew", async () => {
    const routes = new Map<string, ConnectionKey[]>();
    const h = await harness({ hosts: { endpoint: () => ({ provider: "fake", clientId: "client-1", secret: "secret-a" }), route: ({ accountId }) => routes.get(accountId) ?? [] } });
    await h.connect("tenant-a", "acct-1");
    routes.set("acct-1", [h.handle("tenant-a").key]);
    const send = (deliveryId: string) => h.connections.intake({ endpointId: "ep-a", request: h.provider.signWebhook({ secret: "secret-a", url: URL_A, deliveryId, signedAt: h.clock.t, events: [{ accountId: "acct-1", hint: deliveryId }] }) });
    await send("d-1");
    h.clock.t += DAY + 30_000;
    expect(await send("d-1")).toMatchObject({ stamped: 0, duplicates: 1 });
    h.clock.t += 31_000;
    expect(await send("d-2")).toMatchObject({ stamped: 1 });
    expect((await h.handle("tenant-a").hints()).map((hint) => hint.hint)).toEqual(["d-1", "d-2"]);
    expect(Object.keys(h.doc("tenant-a")!.receipts)).toEqual(['["ep-a","d-2",0]']);
  });

  it("a run consumes the hints it saw, not one stamped again under the same id while it ran", async () => {
    const routes = new Map<string, ConnectionKey[]>();
    const h = await harness({ hosts: { endpoint: () => ({ provider: "fake", clientId: "client-1", secret: "secret-a" }), route: ({ accountId }) => routes.get(accountId) ?? [] } });
    await h.connect("tenant-a", "acct-1");
    routes.set("acct-1", [h.handle("tenant-a").key]);
    const send = () => h.connections.intake({ endpointId: "ep-a", request: h.provider.signWebhook({ secret: "secret-a", url: URL_A, deliveryId: "d-1", signedAt: h.clock.t, events: [{ accountId: "acct-1", hint: "x" }] }) });
    await send();
    h.provider.addResources("acct-1", five(h));
    const release = h.provider.holdSecondPage();
    const run = h.handle("tenant-a").runSync({ sink: recordingSink().sink });
    await tick();
    // The receipt has lapsed and the same delivery id arrives again while the run is in progress.
    h.store.tamper(h.handle("tenant-a").key, (doc) => { doc.receipts = {}; doc.hints['["ep-a","d-1",0]'] = { hint: "x", at: doc.hints['["ep-a","d-1",0]']!.at, rev: 999 }; });
    release();
    expect((await run).status).toBe("completed");
    expect(await h.handle("tenant-a").hints()).toHaveLength(1);
  });

  it("uses the configuration it validated, whatever happens to the strategy object afterwards", async () => {
    const server = createFakeOAuthServer({ origin: "https://crm.test", rotate: true });
    const strategy: ProviderStrategy = { ...acmeCrm, oauth: { ...acmeCrm.oauth, refreshTokens: { rotating: { maxUnanswered: 1 } } } };
    const clock = { t: 1_700_000_000_000 };
    const store = createMemoryStore({ now: () => clock.t });
    const connections = createConnections({ store, strategies: [strategy], hosts: { client: () => ({ clientId: "client-1", clientSecret: "client-secret" }) }, stateKey: () => STATE_KEY, sealer: aesGcmSealer({ keyProvider: () => SEAL_KEY }), fetch: server.fetch, now: () => clock.t });
    const handle = connections.forTenant("tenant-a", { kind: "tenant" }).connection("acme-crm", "conn-1");
    const started = await handle.beginConnect({ actorId: "actor-1", redirectUri: "https://app.test/callback" });
    const result = await connections.completeConnect({ state: new URL(started.authorizeUrl).searchParams.get("state")!, cookieValue: started.cookie.value, code: server.code("acct-1"), session, authorize: () => true });
    if (result.status !== "connected") throw new Error(result.reason);
    strategy.oauth.tokenUrl = "http://evil.test/token";
    (strategy.oauth.refreshTokens as { rotating: { maxUnanswered: number } }).rotating.maxUnanswered = Number.POSITIVE_INFINITY;
    clock.t += HOUR;
    server.nextSuccess.push("truncated");
    const expect_ = { grantRevision: result.grantRevision, accountId: result.accountId };
    expect(await code(handle.accessToken(expect_))).toBe("provider_unavailable");
    expect(server.calls.token).toBe(2);
    expect(await code(handle.accessToken(expect_))).toBe("needs_reconnect");
    expect(server.calls.token).toBe(2);
  });

  it("rejects webhook durations that would switch freshness or deduplication off", () => {
    const make = (webhook: Partial<NonNullable<ProviderStrategy["webhook"]>>) => () => {
      const base = createFakeProvider().strategy;
      return createConnections({ store: createMemoryStore(), strategies: [{ ...base, webhook: { ...base.webhook!, ...webhook } }], hosts: { client: () => ({ clientId: "c", clientSecret: "s" }) }, stateKey: () => STATE_KEY });
    };
    expect(make({ toleranceMs: Number.NaN })).toThrow(/invalid_strategy/);
    expect(make({ retryHorizonMs: -1 })).toThrow(/invalid_strategy/);
    expect(make({ toleranceMs: Number.POSITIVE_INFINITY })).toThrow(/invalid_strategy/);
  });

  it("the insecure-URL override allows http only", () => {
    const make = (tokenUrl: string) => () => {
      const base = createFakeProvider().strategy;
      return createConnections({ store: createMemoryStore(), strategies: [{ ...base, oauth: { ...base.oauth, tokenUrl } }], hosts: { client: () => ({ clientId: "c", clientSecret: "s" }) }, stateKey: () => STATE_KEY, allowInsecureUrls: true });
    };
    expect(make("http://provider.test/token")).not.toThrow();
    expect(make("ftp://provider.test/token")).toThrow(/invalid_strategy/);
  });

  it("the redirect URI sent to the provider is the one that was signed", async () => {
    const h = await harness();
    let reads = 0;
    const input = { actorId: "actor-1", get redirectUri() { reads += 1; return reads === 1 ? "https://app.test/callback" : "https://evil.test/callback"; } };
    const started = await h.handle("tenant-a").beginConnect(input);
    const url = new URL(started.authorizeUrl);
    const signed = JSON.parse(Buffer.from(url.searchParams.get("state")!.split(".")[0]!, "base64url").toString("utf8")) as { redirectUri: string };
    expect(url.searchParams.get("redirect_uri")).toBe(signed.redirectUri);
    expect(signed.redirectUri).toBe("https://app.test/callback");
    expect(started.cookie.attributes.path).toBe("/callback");
  });

  it("keeps only known OAuth error codes, and a classifier that throws does not escape", async () => {
    expect(new OAuthTokenError(400, "privatevalue").oauthError).toBeNull();
    expect(new OAuthTokenError(400, "privatevalue").message).not.toContain("privatevalue");
    expect(new OAuthTokenError(400, "invalid_grant").oauthError).toBe("invalid_grant");
    const h = await harness({ provider: { classifyError: () => { throw new Error("classifier saw at-secret"); } } });
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    h.provider.refreshScript.push("terminal");
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("provider_unavailable");
    expect(h.doc("tenant-a")!.record?.state).toBe("live");
    expect(h.doc("tenant-a")!.unanswered?.count).toBe(1);
  });

  it("a 5xx answer does not give a rotating token's allowance back", async () => {
    const server = createFakeOAuthServer({ origin: "https://crm.test", rotate: true });
    const clock = { t: 1_700_000_000_000 };
    const store = createMemoryStore({ now: () => clock.t });
    const connections = createConnections({ store, strategies: [acmeCrm], hosts: { client: () => ({ clientId: "client-1", clientSecret: "client-secret" }) }, stateKey: () => STATE_KEY, sealer: aesGcmSealer({ keyProvider: () => SEAL_KEY }), fetch: server.fetch, now: () => clock.t });
    const handle = connections.forTenant("tenant-a", { kind: "tenant" }).connection("acme-crm", "conn-1");
    const started = await handle.beginConnect({ actorId: "actor-1", redirectUri: "https://app.test/callback" });
    const result = await connections.completeConnect({ state: new URL(started.authorizeUrl).searchParams.get("state")!, cookieValue: started.cookie.value, code: server.code("acct-1"), session, authorize: () => true });
    if (result.status !== "connected") throw new Error(result.reason);
    clock.t += HOUR;
    const expect_ = { grantRevision: result.grantRevision, accountId: result.accountId };
    server.tokenStatus.push(502, 429);
    expect(await code(handle.accessToken(expect_))).toBe("provider_unavailable");
    expect(Object.values(store.dump())[0]!.unanswered?.count).toBe(1);
    expect(await code(handle.accessToken(expect_))).toBe("provider_unavailable");
    expect(Object.values(store.dump())[0]!.unanswered?.count).toBe(1);
  });

  it("a run displaced by a reconnect records nothing on the new grant and does not hold it up", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", five(h));
    const release = h.provider.holdSecondPage();
    const old = h.handle("tenant-a").runSync({ sink: recordingSink().sink });
    await tick();
    await h.connect("tenant-a", "acct-1");
    expect(h.doc("tenant-a")!.run).toBeNull();
    const fresh = await h.handle("tenant-a").runSync({ sink: recordingSink().sink });
    expect(fresh.status).toBe("completed");
    release();
    expect(await old).toEqual({ status: "displaced" });
    expect(h.doc("tenant-a")!.lastRun).toMatchObject({ ok: true });
  });

  it("a tenant scope keeps the subject it was created with", async () => {
    const h = await harness();
    const subject = { kind: "user", userId: "user-1" } as { kind: "user"; userId: string };
    const scope = h.connections.forTenant("tenant-a", subject);
    (subject as { userId: string }).userId = "user-2";
    expect(scope.connection("fake", "conn-1").key.subject).toEqual({ kind: "user", userId: "user-1" });
  });
});

describe("third review findings", () => {
  const URL_A = "https://app.test/hooks/ep-a";
  const session = { tenantId: "tenant-a", subject: { kind: "tenant" } as Subject, actorId: "actor-1" };

  it("a routed key changed while another is being stamped does not move the hint to another tenant", async () => {
    const holder: { h?: Awaited<ReturnType<typeof harness>> } = {};
    const second = { tenantId: "tenant-b", connectionId: "conn-1", provider: "fake", subject: { kind: "tenant" } as Subject };
    const store = createMemoryStore({ accountRule: "shared", now: () => holder.h?.clock.t ?? 0 });
    const h = await harness({
      store,
      hosts: { endpoint: () => ({ provider: "fake", clientId: "client-1", secret: "secret-a" }), route: () => [holder.h!.handle("tenant-a").key, second] },
      wrap: (inner) => ({
        read: (key) => inner.read(key),
        async write(key, doc, version, options) {
          // The application reuses its key object for another tenant while the first stamp is in flight.
          if (Object.keys(doc.hints).length > 0) second.tenantId = "tenant-c";
          return inner.write(key, doc, version, options);
        },
      }),
    });
    holder.h = h;
    for (const tenant of ["tenant-a", "tenant-b", "tenant-c"]) await h.connect(tenant, "acct-1");
    await h.connections.intake({ endpointId: "ep-a", request: h.provider.signWebhook({ secret: "secret-a", url: URL_A, deliveryId: "d-1", signedAt: h.clock.t, events: [{ accountId: "acct-1", hint: "x" }] }) });
    expect(await h.handle("tenant-b").hints()).toHaveLength(1);
    expect(await h.handle("tenant-c").hints()).toHaveLength(0);
  });

  it("a sync displaced while claiming a refresh from a saved successor leaves that successor reachable", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    h.provider.identifyScript.push("unavailable");
    await h.handle("tenant-a").accessToken(a.expect).catch(() => undefined);
    const successor = h.doc("tenant-a")!.refresh!.credentialId!;
    h.clock.t += 2 * HOUR;
    let writes = 0;
    const racing = h.make((inner) => ({
      read: (key) => inner.read(key),
      async write(key, doc, version, options) {
        writes += 1;
        // Writes: 1 run begin, 2 renewal, 3 the refresh's claim. The run's lease runs out before it marks the send.
        if (writes === 3) h.clock.t += RUN_LEASE + 1;
        return inner.write(key, doc, version, options);
      },
    }));
    expect(await racing.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").runSync({ sink: recordingSink().sink })).toEqual({ status: "displaced" });
    expect(h.doc("tenant-a")!.refresh).toMatchObject({ phase: "saved", credentialId: successor });
    expect(h.provider.calls.refresh).toBe(1);
    const token = await h.handle("tenant-a").accessToken(a.expect);
    expect(h.doc("tenant-a")!.record).toMatchObject({ state: "live", credentialId: token.credentialId });
    expect(h.provider.calls.refresh).toBe(2);
  });

  it("one caller proves a saved token at a time, and a later prover's answer is the one published", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    h.provider.identifyScript.push("unavailable");
    await h.handle("tenant-a").accessToken(a.expect).catch(() => undefined);
    // The earlier prover gets a positive answer and pauses; its lease runs out; a later prover finds the token inactive.
    const release = h.provider.holdIdentify();
    const priorGeneration = h.doc("tenant-a")!.refresh!.generation;
    const early = h.handle("tenant-a").accessToken(a.expect);
    await tick();
    expect(h.doc("tenant-a")!.refresh!.generation).toBeGreaterThan(priorGeneration);
    h.clock.t += LEASE + 1;
    h.provider.identifyScript.push("inactive");
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("needs_reconnect");
    release();
    expect(await code(early)).toBe("needs_reconnect");
    expect(h.doc("tenant-a")!.record).toMatchObject({ state: "needs_reconnect", reason: "refreshed_token_inactive" });
  });

  it("replacing a strategy method after the runtime was built changes nothing", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.provider.strategy.identify = async () => ({ active: true, accountId: "acct-other" });
    expect(await h.handle("tenant-a").verify()).toBe("proved");
    expect((await h.handle("tenant-a").accessToken(a.expect)).accessToken).toMatch(/^at-/);
  });

  it("a token's expiry is counted from when the provider answered, however long sealing takes", async () => {
    const real = aesGcmSealer({ keyProvider: () => SEAL_KEY });
    const clock: { ref?: { t: number } } = {};
    let failNextSeal = false;
    const sealer: Sealer = {
      async seal(plaintext, binding) {
        if (failNextSeal && binding.field === "access_token") {
          failNextSeal = false;
          clock.ref!.t += 30_000;
          throw new Error("retry seal");
        }
        return real.seal(plaintext, binding);
      },
      open: (sealed, binding) => real.open(sealed, binding),
    };
    const h = await harness({ sealer });
    clock.ref = h.clock;
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    const before = h.clock.t;
    failNextSeal = true;
    const token = await h.handle("tenant-a").accessToken(a.expect);
    expect(token.expiresAt).toBe(before + HOUR);
  });

  it("a refresh is not sent when the store commits the mark after the run lease ended", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    const start = h.clock.t;
    let writes = 0;
    // The run lease (10 s) is shorter than the refresh lease (60 s). The store commits the mark after the run lease ended.
    const paused: ConnectionStore = {
      read: (key) => h.store.read(key),
      async write(key, doc, version, options) {
        writes += 1;
        // Writes: 1 run begin, 2 renewal, 3 the refresh's claim, 4 the mark before the send.
        if (writes === 4) h.clock.t = start + 10_001;
        return h.store.write(key, doc, version, options);
      },
    };
    const connections = createConnections({ store: paused, strategies: [h.provider.strategy], hosts: { client: () => ({ clientId: "client-1", clientSecret: "client-secret" }) }, stateKey: () => STATE_KEY, sealer: aesGcmSealer({ keyProvider: () => SEAL_KEY }), now: () => h.clock.t, runLeaseMs: 10_000, refreshLeaseMs: LEASE });
    expect(await connections.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").runSync({ sink: recordingSink().sink })).toEqual({ status: "displaced" });
    expect(writes).toBeGreaterThanOrEqual(4);
    expect(h.provider.calls.refresh).toBe(0);
  });

  it("a page is not written, and a run not completed, when the store commits after the budget", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", five(h));
    const recorded = recordingSink();
    let writes = 0;
    const paused = h.make((inner) => ({
      read: (key) => inner.read(key),
      async write(key, doc, version, options) {
        writes += 1;
        // Writes: 1 begin, 2 and 3 renewals around the token, 4 the renewal before the first page.
        if (writes === 4) h.clock.t += 61_000;
        return inner.write(key, doc, version, options);
      },
    }));
    const result = await paused.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").runSync({ sink: recorded.sink, budget: { deadlineMs: 60_000, attempts: 1 } });
    expect(result).toEqual({ status: "failed", error: "deadline" });
    expect(recorded.calls).toHaveLength(0);
    expect(h.doc("tenant-a")!.cursor).toBeNull();
  });

  it.each(["completion", "failure"] as const)("checks the store deadline on run %s", async (phase) => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    if (phase === "failure") h.provider.fetchScript.push("terminal");
    const delayed = h.make((inner) => ({
      read: (key) => inner.read(key),
      write(key, doc, version, options) {
        if (doc.lastRun?.ok === (phase === "completion")) {
          h.clock.t += phase === "completion" ? 60_001 : RUN_LEASE + 1;
        }
        return inner.write(key, doc, version, options);
      },
    }));
    const result = await delayed.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1")
      .runSync({ sink: recordingSink().sink, budget: { deadlineMs: 60_000 } });
    if (phase === "completion") expect(result).toEqual({ status: "failed", error: "deadline" });
    else {
      expect(result).toEqual({ status: "displaced" });
      expect(h.doc("tenant-a")!.lastRun).toBeNull();
    }
    expect(h.doc("tenant-a")!.cursor).toBeNull();
  });

  it("accounts for the submitted page if the provider reuses its array", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    const page = five(h);
    h.provider.strategy.fetchResources = async function* () { yield { resources: page }; };
    const handle = h.make().forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1");
    const result = await handle.runSync({ sink: { async write() {
      page.length = 1;
      return { written: 1 };
    } } });
    expect(result).toMatchObject({ status: "completed", fetched: 5, complete: false, cursor: null });
  });

  it("the revocation deadline is the one fixed at disconnect, allowing for another instance's clock", async () => {
    const h = await harness({ provider: { revoke: true } });
    await h.connect("tenant-a", "acct-1");
    h.provider.revokeScript.push("transient");
    await h.handle("tenant-a").disconnect();
    expect(h.doc("tenant-a")!.revocation?.deadlineAt).toBe(h.clock.t + DAY);
    // An instance configured with a shorter deadline, 30 seconds ahead of the deadline, deletes nothing.
    const other = createConnections({ store: h.store, strategies: [h.provider.strategy], hosts: { client: () => ({ clientId: "client-1", clientSecret: "s" }) }, stateKey: () => STATE_KEY, now: () => h.clock.t, revocationDeadlineMs: 1000 });
    h.clock.t += DAY + 30_000;
    expect((await other.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").load())?.revocation).toBe("pending");
    expect(h.doc("tenant-a")!.revocation?.credential).not.toBeNull();
  });

  it("a revocation another worker ended is not sent to the provider", async () => {
    const h = await harness({ provider: { revoke: true } });
    await h.connect("tenant-a", "acct-1");
    h.provider.revokeScript.push("transient");
    await h.handle("tenant-a").disconnect();
    let ended = false;
    h.gate.client = async () => {
      if (ended) return;
      ended = true;
      h.gate.client = null;
      expect(await h.handle("tenant-a").revoke()).toBe("done");
    };
    expect(await h.handle("tenant-a").revoke()).toBe("done");
    expect(h.provider.calls.revoke).toBe(2);
  });

  it("repeated disconnects start one retry chain", async () => {
    const h = await harness({ provider: { revoke: true } });
    await h.connect("tenant-a", "acct-1");
    h.provider.revokeScript.push("transient", "transient", "transient");
    await h.handle("tenant-a").disconnect();
    await h.handle("tenant-a").disconnect();
    await h.handle("tenant-a").disconnect();
    expect(h.scheduled).toHaveLength(1);
  });

  it("deliveries whose endpoint and delivery ids join to the same text are still two deliveries", async () => {
    const routes = new Map<string, ConnectionKey[]>();
    const h = await harness({ hosts: { endpoint: () => ({ provider: "fake", clientId: "client-1", secret: "secret-a" }), route: () => routes.get("acct-1") ?? [] } });
    await h.connect("tenant-a", "acct-1");
    routes.set("acct-1", [h.handle("tenant-a").key]);
    const send = (endpointId: string, deliveryId: string) => h.connections.intake({ endpointId, request: h.provider.signWebhook({ secret: "secret-a", url: URL_A, deliveryId, signedAt: h.clock.t, events: [{ accountId: "acct-1", hint: deliveryId }] }) });
    expect(await send("a:b", "c")).toMatchObject({ stamped: 1 });
    expect(await send("a", "b:c")).toMatchObject({ stamped: 1 });
    expect(await h.handle("tenant-a").hints()).toHaveLength(2);
  });

  it("an overflow marker stamped again in the same millisecond is not consumed by a run that saw the first", async () => {
    const routes = new Map<string, ConnectionKey[]>();
    const h = await harness({ hosts: { endpoint: () => ({ provider: "fake", clientId: "client-1", secret: "secret-a" }), route: () => routes.get("acct-1") ?? [] } });
    await h.connect("tenant-a", "acct-1");
    routes.set("acct-1", [h.handle("tenant-a").key]);
    const send = (deliveryId: string, count: number) => h.connections.intake({ endpointId: "ep-a", request: h.provider.signWebhook({ secret: "secret-a", url: URL_A, deliveryId, signedAt: h.clock.t, events: Array.from({ length: count }, (_, i) => ({ accountId: "acct-1", hint: `h${i}` })) }) });
    await send("d-1", 101);
    h.provider.addResources("acct-1", five(h));
    const release = h.provider.holdSecondPage();
    const run = h.handle("tenant-a").runSync({ sink: recordingSink().sink });
    await tick();
    await send("d-2", 1);
    release();
    expect((await run).status).toBe("completed");
    expect((await h.handle("tenant-a").hints()).map((hint) => hint.id)).toEqual(["resync"]);
  });

  it.each([
    ["more outcomes than resources", { written: 1, unchanged: 1, deferred: 1 }],
    ["a negative count", { written: 3, unchanged: -1 }],
    ["a fractional count", { written: 1.5, unchanged: 0.5 }],
  ])("a sink result with %s does not move the cursor", async (_name, outcome) => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", [{ externalId: "a", occurredAt: at(h, -2000) }, { externalId: "b", occurredAt: at(h, -1000) }]);
    expect(await h.handle("tenant-a").runSync({ sink: { write: async () => outcome } })).toMatchObject({ status: "completed", complete: false, cursor: null });
  });

  it("a rotating provider with no hard limit backs off after an unanswered refresh and never forces a reconnect", async () => {
    const h = await harness({ provider: { refreshTokens: { rotating: {} } } });
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR - 4 * 60_000;
    const current = h.doc("tenant-a")!.record!.credentialId;
    for (let i = 0; i < 6; i += 1) h.provider.refreshScript.push("drop");
    // First call sends and gets no answer; the token is still valid, so it is served.
    expect((await h.handle("tenant-a").accessToken(a.expect)).credentialId).toBe(current);
    expect(h.provider.calls.refresh).toBe(1);
    // Inside the 30 second backoff nothing is sent.
    h.clock.t += 10_000;
    expect((await h.handle("tenant-a").accessToken(a.expect)).credentialId).toBe(current);
    expect(h.provider.calls.refresh).toBe(1);
    // After it, one more is sent; then the wait doubles.
    h.clock.t += 21_000;
    await h.handle("tenant-a").accessToken(a.expect);
    expect(h.provider.calls.refresh).toBe(2);
    h.clock.t += 31_000;
    await h.handle("tenant-a").accessToken(a.expect);
    expect(h.provider.calls.refresh).toBe(2);
    h.clock.t += 30_000;
    await h.handle("tenant-a").accessToken(a.expect);
    expect(h.provider.calls.refresh).toBe(3);
    // Past expiry, with the provider still silent: unavailable, not a reconnect.
    h.clock.t += HOUR;
    for (let i = 0; i < 3; i += 1) {
      expect(await code(h.handle("tenant-a").accessToken(a.expect))).toBe("provider_unavailable");
      h.clock.t += 16 * 60_000;
    }
    expect(h.doc("tenant-a")!.record?.state).toBe("live");
    // The provider comes back and the same refresh token still works.
    h.provider.refreshScript.length = 0;
    expect((await h.handle("tenant-a").accessToken(a.expect)).accessToken).toMatch(/^at-/);
  });

  it("store conformance fails a store that ignores the write deadline on updates", async () => {
    const lax = (): ConnectionStore => {
      const inner = createMemoryStore();
      return { read: (k) => inner.read(k), write: (k, d, v, o) => inner.write(k, d, v, v === null ? o : o?.bind ? { bind: o.bind } : undefined) };
    };
    const failed = await Promise.all(storeConformance(lax, { accountRule: "exclusive" }).map((test) => test.run().then(() => null, () => test.name)));
    expect(failed.filter(Boolean)).toEqual(["refuses a write whose deadline has passed and writes nothing"]);
  });
});

describe("fourth review findings", () => {
  it.each([true, false])("captures the page before renewal with provider cursor %s", async (ownsCursor) => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    const time = at(h, -1000);
    const expectedCursor = ownsCursor ? "first" : time.toISOString();
    const timestamp = time.getTime();
    const fields = { label: "at yield" };
    const page = { resources: [{ externalId: "first", occurredAt: time, fields }], cursor: ownsCursor ? "first" : undefined };
    let yielded = false;
    h.provider.strategy.fetchResources = async function* () {
      yielded = true;
      yield page;
    };
    const connections = h.make((inner) => ({
      async read(key) {
        if (yielded) {
          yielded = false;
          page.resources.length = 0;
          time.setTime(1);
          fields.label = "reused";
          if (ownsCursor) page.cursor = "reused";
        }
        return inner.read(key);
      },
      write: inner.write.bind(inner),
    }));
    const recorded = recordingSink();
    const result = await connections.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").runSync({ sink: recorded.sink });
    expect(recorded.calls.map((call) => call.ids)).toEqual([["first"]]);
    expect(recorded.rows.get("first")).toEqual({ externalId: "first", occurredAt: new Date(timestamp), fields: { label: "at yield" } });
    expect(result).toMatchObject({ complete: true, fetched: 1, cursor: expectedCursor });
  });

  it.each([1, 2])("preserves the rotating refresh token across %i expiries during proof", async (expiries) => {
    const h = await harness({ provider: { expiresInSeconds: 20 } });
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    const identify = h.provider.strategy.identify.bind(h.provider.strategy);
    let remaining = expiries;
    h.provider.strategy.identify = async (ctx) => {
      if (remaining > 0) {
        remaining -= 1;
        h.clock.t += 20_001;
      }
      return identify(ctx);
    };
    const handle = h.make().forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1");
    if (expiries === 2) {
      expect(await code(handle.accessToken(a.expect))).toBe("provider_unavailable");
      expect(h.provider.calls.refresh).toBe(2);
      expect(h.doc("tenant-a")!.refresh?.phase).toBe("saved");
    }
    const token = await handle.accessToken(a.expect);
    expect(token.expiresAt).toBeGreaterThan(h.clock.t);
    expect(h.provider.calls.refresh).toBe(expiries + 1);
    expect((await handle.load())?.state).toBe("live");
  });

  it.each([
    ["renewal", "worker"], ["renewal", "store"], ["completion", "worker"], ["completion", "store"],
  ])("enforces the budget during %s with the %s clock ahead", async (phase, ahead) => {
    let storeTime = 1_700_000_000_000;
    const h = await harness({ store: createMemoryStore({ now: () => storeTime }) });
    await h.connect("tenant-a", "acct-1");
    let delayRead = false;
    h.provider.strategy.fetchResources = async function* () {
      delayRead = true;
      if (phase === "renewal") yield { resources: five(h) };
    };
    const connections = h.make((inner) => ({
      async read(key) {
        if (delayRead) {
          delayRead = false;
          if (ahead === "worker") h.clock.t += 1001;
          else storeTime += 1001;
        }
        return inner.read(key);
      },
      write: inner.write.bind(inner),
    }));
    const recorded = recordingSink();
    const result = await connections.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1")
      .runSync({ sink: recorded.sink, budget: { deadlineMs: 1000 } });
    expect(recorded.calls).toHaveLength(0);
    expect(result).toEqual({ status: "failed", error: "deadline" });
    expect(h.doc("tenant-a")!.run).toBeNull();
    expect(h.doc("tenant-a")!.cursor).toBeNull();
  });
});

it("skips the sink when the page renewal acknowledgment arrives after the deadline", async () => {
  const h = await harness();
  await h.connect("tenant-a", "acct-1");
  let pageYielded = false;
  h.provider.strategy.fetchResources = async function* () {
    pageYielded = true;
    yield { resources: five(h) };
  };
  const connections = h.make((inner) => ({
    read: inner.read.bind(inner),
    async write(key, doc, version, options) {
      const result = await inner.write(key, doc, version, options);
      if (pageYielded && result === "written" && doc.run) {
        pageYielded = false;
        h.clock.t += 1001;
      }
      return result;
    },
  }));
  const recorded = recordingSink();
  const result = await connections.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1")
    .runSync({ sink: recorded.sink, budget: { deadlineMs: 1000 } });
  expect(recorded.calls).toHaveLength(0);
  expect(result).toEqual({ status: "failed", error: "deadline" });
  expect(h.doc("tenant-a")!.cursor).toBeNull();
  expect(h.doc("tenant-a")!.run).toBeNull();
});

describe("sixth review findings", () => {
  it("starts no sink write when renewal acknowledgment arrives at lease expiry", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    let yielded = false;
    h.provider.strategy.fetchResources = async function* () {
      yielded = true;
      yield { resources: five(h) };
    };
    const connections = h.make((inner) => ({
      read: inner.read.bind(inner),
      async write(key, doc, version, options) {
        const result = await inner.write(key, doc, version, options);
        if (yielded && result === "written" && doc.run) h.clock.t = doc.run.expiresAt;
        return result;
      },
    }));
    const recorded = recordingSink();
    const result = await connections.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1")
      .runSync({ sink: recorded.sink, budget: { deadlineMs: 2 * RUN_LEASE } });
    expect(recorded.calls).toHaveLength(0);
    expect(result).toEqual({ status: "displaced" });
    expect(h.doc("tenant-a")!.cursor).toBeNull();
  });

  it.each(["before fetch", "empty page", "sink write"])("starts no provider work past budget after %s", async (phase) => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    const start = h.clock.t;
    const late: string[] = [];
    let yielded = false;
    let closed = false;
    h.provider.strategy.fetchResources = () => {
      if (h.clock.t > start + 1000) late.push("fetch");
      return (async function* () {
        try {
          if (h.clock.t > start + 1000) late.push("first next");
          yielded = true;
          yield { resources: phase === "empty page" ? [] : five(h) };
          if (h.clock.t > start + 1000) late.push("second next");
        } finally {
          closed = true;
        }
      })();
    };
    let renewals = 0;
    const connections = h.make((inner) => ({
      read: inner.read.bind(inner),
      async write(key, doc, version, options) {
        const result = await inner.write(key, doc, version, options);
        if (result === "written" && doc.run && options?.notAfter !== undefined) {
          renewals++;
          if ((phase === "before fetch" && renewals === 2) || (phase === "empty page" && yielded)) h.clock.t = start + 1001;
        }
        return result;
      },
    }));
    const result = await connections.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").runSync({
      budget: { deadlineMs: 1000 },
      sink: { async write(resources) {
        if (phase === "sink write") h.clock.t = start + 1001;
        return { written: resources.length };
      } },
    });
    expect(late).toEqual([]);
    expect(closed).toBe(phase !== "before fetch");
    expect(result).toEqual({ status: "failed", error: "deadline" });
    expect(h.doc("tenant-a")!.cursor).toBeNull();
  });
});

describe("iterator cleanup on early exit", () => {
  it.each(["terminal rejection", "deadline", "displacement"] as const)(
    "preserves %s when closing the provider iterator fails",
    async (cause) => {
      const h = await harness();
      await h.connect("tenant-a", "acct-1");
      let fetches = 0;
      let closes = 0;
      h.provider.strategy.fetchResources = () => {
        fetches++;
        return {
          [Symbol.asyncIterator]() {
            return {
              async next() {
                if (cause === "terminal rejection") throw new OAuthTokenError(400, "invalid_grant");
                return { done: false as const, value: { resources: five(h) } };
              },
              async return() {
                await tick();
                closes++;
                throw new Error("iterator cleanup failed");
              },
            };
          },
        };
      };
      const result = await h.make().forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").runSync({
        budget: { attempts: 3, backoffMs: 1, deadlineMs: 1000 },
        sink: { async write(resources) {
          if (cause === "displacement") return { written: 0, fenced: true };
          h.clock.t += 1001;
          return { written: resources.length };
        } },
      });
      const doc = h.doc("tenant-a")!;
      if (cause === "displacement") {
        expect(result).toEqual({ status: "displaced" });
        expect(doc.lastRun).toBeNull();
      } else {
        const error = cause === "terminal rejection" ? "fetch_rejected" : "deadline";
        expect({ fetches, result, storedError: doc.lastRun?.error }).toEqual({
          fetches: 1, result: { status: "failed", error }, storedError: error,
        });
        expect(doc.run).toBeNull();
      }
      expect(fetches).toBe(1);
      expect(closes).toBe(1);
      expect(doc.cursor).toBeNull();
    },
  );
});

describe("account connection contract regressions", () => {
  it.each(["sync", "disconnect"])("propagates a store boundary error during %s", async (action) => {
    const h = await harness({ provider: { revoke: true } });
    await h.connect("tenant-a", "acct-1");
    let rejectNextRead = false;
    const runtime = h.make((inner) => ({
      async read(key) {
        if (rejectNextRead) {
          rejectNextRead = false;
          throw new ConnectionError("tenant_boundary", key.connectionId);
        }
        return inner.read(key);
      },
      async write(key, doc, version, options) {
        const result = await inner.write(key, doc, version, options);
        if (result === "written" && (doc.run || doc.retiredAt !== null)) rejectNextRead = true;
        return result;
      },
    }));
    const handle = runtime.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1");
    expect(await code(action === "sync" ? handle.runSync({ sink: recordingSink().sink }) : handle.disconnect())).toBe("tenant_boundary");
    expect(h.doc("tenant-a")!.lastRun).toBeNull();
    expect(h.scheduled).toHaveLength(0);
  });

  it("an answered transient refresh restores the previous unanswered timestamp", async () => {
    const h = await harness({ provider: { refreshTokens: { rotating: {} } } });
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    h.provider.refreshScript.push("drop", "transient");
    const handle = h.handle("tenant-a");
    await code(handle.accessToken(a.expect));
    const first = h.doc("tenant-a")!.unanswered;
    h.clock.t += 30_000;
    await code(handle.accessToken(a.expect));
    expect(h.doc("tenant-a")!.unanswered).toEqual(first);
    expect(await code(handle.accessToken(a.expect))).toBe("resolved");
    expect(h.provider.calls.refresh).toBe(3);
  });

  it("preserves the purge quiet period across reconnect and disconnect", async () => {
    const h = await harness();
    await h.connect("tenant-a", "acct-1");
    h.provider.addResources("acct-1", five(h));
    const entered = Promise.withResolvers<void>();
    const release = Promise.withResolvers<void>();
    const handle = h.handle("tenant-a");
    const run = handle.runSync({ sink: { async write(resources) {
      entered.resolve();
      await release.promise;
      return { written: resources.length };
    } } });
    try {
      await entered.promise;
      expect(h.doc("tenant-a")!.run).not.toBeNull();
      await h.connect("tenant-a", "acct-1");
      await handle.disconnect();
      expect(await handle.purge({ purgeResources: async () => {} })).toEqual({ status: "refused", reason: "run_in_flight" });
    } finally {
      release.resolve();
      await run;
    }
  });

  it("uses configured clock skew for state issued by a faster instance", async () => {
    const h = await harness();
    const started = await h.begin("tenant-a");
    const runtime = createConnections({ store: h.store, strategies: [h.provider.strategy], hosts: { client: () => ({ clientId: "client-1", clientSecret: "client-secret" }) }, stateKey: () => STATE_KEY, sealer: aesGcmSealer({ keyProvider: () => SEAL_KEY }), now: () => h.clock.t - 90_000, clockSkewMs: 120_000 });
    expect(await runtime.completeConnect({ ...started, code: h.provider.code("acct-1"), session: { tenantId: "tenant-a", subject: { kind: "tenant" }, actorId: "actor-1" }, authorize: () => true })).toMatchObject({ status: "connected" });
  });

  it("starts the saved-token proof lease when the refreshed token is saved", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    const refresh = h.provider.strategy.refresh!.bind(h.provider.strategy);
    h.provider.strategy.refresh = async (ctx) => {
      h.clock.t += LEASE - 1;
      return refresh(ctx);
    };
    let savedUntil: number | undefined;
    const runtime = h.make((inner) => ({
      read: inner.read.bind(inner),
      write(key, doc, version, options) {
        if (doc.refresh?.phase === "saved") savedUntil = doc.refresh.expiresAt;
        return inner.write(key, doc, version, options);
      },
    }));
    h.clock.t += HOUR;
    await runtime.forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1").accessToken(a.expect);
    expect(savedUntil).toBe(h.clock.t + LEASE);
  });

  it("releases the saved proof lease on an unsuccessful chained refresh", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.clock.t += HOUR;
    h.provider.identifyScript.push("unavailable");
    await code(h.handle("tenant-a").accessToken(a.expect));
    h.clock.t += HOUR;
    h.provider.refreshScript.push("transient");
    await code(h.handle("tenant-a").accessToken(a.expect));
    expect(h.doc("tenant-a")!.refresh).toMatchObject({ phase: "saved", expiresAt: h.clock.t });
  });

  it("reports reconnect after a slow terminal refresh commits", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.provider.strategy.refresh = async () => {
      h.clock.t += 5 * LEASE;
      throw new OAuthTokenError(400, "invalid_grant");
    };
    h.clock.t += HOUR;
    const handle = h.make().forTenant("tenant-a", { kind: "tenant" }).connection("fake", "conn-1");
    expect(await code(handle.accessToken(a.expect))).toBe("needs_reconnect");
    expect((await handle.load())?.state).toBe("needs_reconnect");
  });
});
