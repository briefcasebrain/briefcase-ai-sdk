import { randomBytes } from "node:crypto";

import { describe, expect, it } from "vitest";

import {
  aesGcmSealer,
  connectionHealth,
  ConnectionError,
  createConnections,
  type ConnectionKey,
  type ConnectionStore,
  type ConnectionView,
  type ProviderStrategy,
  type Subject,
} from "../src/connections/index.js";
import { createFakeOAuthServer, createFakeProvider, createMemoryStore, providerConformance, storeConformance, type MemoryStore } from "../src/connections/testing.js";

const SEAL_KEY = randomBytes(32);
const STATE_KEY = randomBytes(32);
const LEASE = 60_000;
const HOUR = 3_600_000;

type ProviderOptions = Parameters<typeof createFakeProvider>[0];

function harness(options: { provider?: ProviderOptions; store?: MemoryStore; wrap?: (store: ConnectionStore) => ConnectionStore; sealer?: boolean } = {}) {
  const clock = { t: 1_700_000_000_000 };
  const store = options.store ?? createMemoryStore();
  const provider = createFakeProvider(options.provider);
  const gate: { client: null | (() => Promise<void>) } = { client: null };
  const make = (wrap?: (store: ConnectionStore) => ConnectionStore, sealer = true) =>
    createConnections({
      store: wrap ? wrap(store) : store,
      strategies: [provider.strategy],
      hosts: {
        async client() {
          await gate.client?.();
          return { clientId: "client-1", clientSecret: "client-secret" };
        },
      },
      stateKey: () => STATE_KEY,
      ...(sealer ? { sealer: aesGcmSealer({ keyProvider: () => SEAL_KEY }) } : {}),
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
  return { clock, store, provider, connections, make, handle, begin, connect, doc, gate };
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
    const viaBlind = h.make(blind).forTenant("tenant-b").connection("fake", "conn-1");
    expect(await code(viaBlind.load())).toBe("tenant_boundary");
    expect(await code(viaBlind.accessToken(a.expect))).toBe("tenant_boundary");
    expect(await code(viaBlind.verify())).toBe("tenant_boundary");
    expect(await code(viaBlind.disconnect())).toBe("tenant_boundary");
    expect(await code(viaBlind.beginConnect({ actorId: "x", redirectUri: "https://app.test/callback" }))).toBe("tenant_boundary");
    expect(JSON.stringify(h.store.dump())).toBe(before);
  });

  it("the reference store passes store conformance", async () => {
    for (const test of storeConformance(createMemoryStore)) await test.run();
  });

  it("store conformance fails a store that ignores the tenant", async () => {
    const blind = (): ConnectionStore => {
      const inner = createMemoryStore();
      return {
        read: (key) => inner.read({ ...key, tenantId: "one" }),
        write: (key, doc, version, options) => inner.write({ ...key, tenantId: "one" }, doc, version, options),
      };
    };
    const outcomes = await Promise.all(storeConformance(blind).map((test) => test.run().then(() => "pass", () => "fail")));
    expect(outcomes).toContain("fail");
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

  it("a callback process that dies right after sealing leaves nothing on a disconnected connection", async () => {
    const h = await harness();
    const started = await h.begin("tenant-a");
    h.gate.client = async () => {
      h.gate.client = null;
      await h.handle("tenant-a").disconnect();
    };
    // Write 1 is the claim. The disconnect goes through the healthy store. Write 2 would be the sealed credential.
    const dying = h.make(dyingStore(2));
    await dying.completeConnect({ ...started, code: h.provider.code("acct-1"), session: { tenantId: "tenant-a", subject: { kind: "tenant" }, actorId: "actor-1" }, authorize: () => true }).catch(() => undefined);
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
      // The orphan is removed by the next claim after the signed deadline.
      h.clock.t += 10 * 60_000 + 1;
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
    await h.make(dyingStore(writes)).forTenant("tenant-a").connection("fake", "conn-1").accessToken(a.expect).catch(() => undefined);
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
    expect(await h.handle("tenant-a").disconnect()).toBe("retired");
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
    const outcome = await code(h.handle("tenant-a").accessToken(a.expect));
    expect(outcome).toMatch(/^other:/);
    expect(outcome).not.toContain("at-");
  });

  it("does not open an access token placed in the refresh token field", async () => {
    const h = await harness();
    const a = await h.connect("tenant-a", "acct-1");
    h.store.tamper(h.handle("tenant-a").key, (doc) => {
      const own = doc.credentials[doc.record!.credentialId!]!;
      own.refreshToken = own.accessToken;
    });
    h.clock.t += HOUR;
    expect(await code(h.handle("tenant-a").accessToken(a.expect))).toMatch(/^other:/);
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
    const plain = h.make(undefined, false).forTenant("tenant-a").connection("fake", "conn-1");
    expect((await plain.health())?.status).toBe("healthy");
    expect(await code(plain.accessToken(a.expect))).toBe("no_sealer");
    expect(await plain.disconnect()).toBe("retired");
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
    expect(await h.handle("tenant-a").disconnect()).toBe("retired");
    expect(await h.handle("tenant-a").disconnect()).toBe("already_retired");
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
])("a provider that is configuration plus identify: %o", (strategy, origin, rotate) => {
  const cases = providerConformance(strategy, async () => {
    const server = createFakeOAuthServer({ origin, rotate });
    const clock = { t: 1_700_000_000_000 };
    const store = createMemoryStore();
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
        const handle = connections.forTenant("tenant-a").connection(strategy.provider, "conn-1");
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
          accessToken: () => handle.accessToken(expect),
          advancePastExpiry: () => { clock.t += HOUR + 1; },
          state: async () => (await handle.load())?.state,
        };
      },
    };
  });
  it.each(cases.map((test) => [test.name, test] as const))("%s", async (_name, test) => {
    await test.run();
  });
});
