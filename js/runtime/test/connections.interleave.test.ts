import { randomBytes } from "node:crypto";

import { describe, expect, it } from "vitest";

import { aesGcmSealer, ConnectionError, createConnections, type ConnectionDoc, type ConnectionKey, type ConnectionStore, type ProviderStrategy } from "../src/connections/index.js";
import { createFakeProvider, createMemorySink, createMemoryStore } from "../src/connections/testing.js";

const SEAL_KEY = randomBytes(32);
const STATE_KEY = randomBytes(32);
const SEEDS = Number(process.env.INTERLEAVE_SEEDS ?? 400);

function prng(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const settle = () => new Promise<void>((resolve) => setImmediate(resolve));

/**
 * Runs several operations on one connection at once. Every store, provider, sink and sleep call
 * is a point where the operation stops until the scheduler picks it, in an order drawn from the
 * seed, with the clock moved between steps. Invariants are checked after every step.
 */
async function explore(seed: number): Promise<string[]> {
  const random = prng(seed);
  const pick = <T,>(items: readonly T[]): T => items[Math.floor(random() * items.length)]!;
  const trace: string[] = [];
  const clock = { t: 1_700_000_000_000 };
  const waiting: { label: string; resume: () => void }[] = [];
  let gated = false;
  const point = (label: string): Promise<void> => (gated ? new Promise<void>((resume) => waiting.push({ label, resume })) : Promise.resolve());

  const memory = createMemoryStore({ now: () => clock.t });
  const store: ConnectionStore = {
    async read(key) {
      await point("read");
      return memory.read(key);
    },
    async write(key, doc, version, options) {
      await point("write");
      return memory.write(key, doc, version, options);
    },
  };
  const provider = createFakeProvider({
    revoke: true,
    now: () => clock.t,
    refreshTokens: pick<ProviderStrategy["oauth"]["refreshTokens"]>(["stable", { rotating: { maxUnanswered: 2 } }, { rotating: {} }]),
  });
  const raw = provider.strategy;
  const strategy: ProviderStrategy = {
    ...raw,
    identify: async (ctx) => {
      await point("identify");
      return raw.identify(ctx);
    },
    exchangeCode: async (ctx) => {
      await point("exchange");
      return raw.exchangeCode!(ctx);
    },
    refresh: async (ctx) => {
      await point("refresh");
      return raw.refresh!(ctx);
    },
    revoke: async (ctx) => {
      await point("revoke");
      return raw.revoke!(ctx);
    },
    async *fetchResources(ctx) {
      for await (const page of raw.fetchResources!(ctx)) {
        await point("page");
        yield page;
      }
    },
  };
  const sink = createMemorySink();
  const keyA: ConnectionKey = { tenantId: "tenant-a", connectionId: "conn-1", provider: "fake", subject: { kind: "tenant" } };
  const connections = createConnections({
    store,
    strategies: [strategy],
    hosts: {
      client: () => ({ clientId: "client-1", clientSecret: "client-secret" }),
      endpoint: () => ({ provider: "fake", clientId: "client-1", secret: "secret-a" }),
      route: () => [keyA],
    },
    stateKey: () => STATE_KEY,
    sealer: aesGcmSealer({ keyProvider: () => SEAL_KEY }),
    now: () => clock.t,
    sleep: async (ms) => {
      clock.t += ms;
      await point("sleep");
    },
    schedule: () => undefined,
    revocationAttempts: 1,
  });
  const handle = (tenantId: string) => connections.forTenant(tenantId, { kind: "tenant" }).connection("fake", "conn-1");
  const connect = async (tenantId: string, accountId: string) => {
    const started = await handle(tenantId).beginConnect({ actorId: "actor-1", redirectUri: "https://app.test/callback" });
    return connections.completeConnect({
      state: new URL(started.authorizeUrl).searchParams.get("state")!,
      cookieValue: started.cookie.value,
      code: provider.code(accountId),
      session: { tenantId, subject: { kind: "tenant" }, actorId: "actor-1" },
      authorize: () => true,
    });
  };

  const first = await connect("tenant-a", "acct-1");
  await connect("tenant-b", "acct-2");
  if (first.status !== "connected") throw new Error("setup failed");
  let expectGrant = { grantRevision: first.grantRevision, accountId: "acct-1" };
  provider.addResources("acct-1", [1, 2, 3, 4, 5].map((n) => ({ externalId: `r${n}`, occurredAt: new Date(clock.t - n * 1000) })));
  clock.t += pick([0, 50 * 60_000, 56 * 60_000, 61 * 60_000]);
  // Provider faults, drawn from the seed: answers that never arrive, are lost after the provider acted, or are errors.
  for (let i = 0; i < 4; i += 1) {
    if (random() < 0.4) provider.refreshScript.push(pick(["drop", "lost", "transient", "ok"] as const));
    if (random() < 0.4) provider.identifyScript.push(pick(["unavailable", "inactive", "ok", "ok"] as const));
  }

  const docOf = (tenantId: string): ConnectionDoc => Object.values(memory.dump()).find((doc) => doc.key.tenantId === tenantId)!;
  const neighbour = JSON.stringify(docOf("tenant-b"));
  let lastGeneration = docOf("tenant-a").generation;
  const failures: string[] = [];
  const fail = (message: string) => failures.push(`seed ${seed}: ${message} after [${trace.join(", ")}]`);

  const check = () => {
    if (JSON.stringify(docOf("tenant-b")) !== neighbour) fail("another tenant's connection changed");
    const doc = docOf("tenant-a");
    if (doc.generation < lastGeneration) fail("the generation went down");
    lastGeneration = doc.generation;
    const ids = Object.keys(doc.credentials);
    if (doc.retiredAt !== null && ids.length > 0) fail("a credential outlived the disconnect");
    if (doc.retiredAt === null && doc.record?.credentialId && !doc.credentials[doc.record.credentialId]) fail("the record points at a credential that is gone");
    const reachable = new Set([doc.record?.credentialId, doc.refresh?.credentialId, ...Object.values(doc.connects).map((attempt) => attempt.credentialId)]);
    for (const id of ids) if (!reachable.has(id)) fail("a stored credential is unreachable");
    if (doc.record && doc.record.proofAnswered > doc.record.proofAsked) fail("a proof was answered that was never asked");
  };

  let pending = 0;
  let purged = false;
  const run = (name: string, start: () => Promise<unknown>, onResult?: (value: unknown) => Promise<void> | void) => {
    pending += 1;
    trace.push(`start ${name}`);
    start()
      .then(
        async (value) => {
          await onResult?.(value);
        },
        (error: unknown) => {
          if (!(error instanceof ConnectionError)) fail(`${name} threw ${String(error)}`);
        },
      )
      .finally(() => {
        pending -= 1;
      });
  };
  const tokenOp = () => {
    const expected = expectGrant;
    run("accessToken", () => handle("tenant-a").accessToken(expected), async (value) => {
      const token = value as { accessToken: string; expiresAt: number | null; credentialId: string };
      // Nothing can interleave between the decision to serve and the return, so the record must still say so.
      const record = docOf("tenant-a").record;
      if (docOf("tenant-a").retiredAt === null && record?.credentialId === token.credentialId && !(record.state === "live" && record.proof.result === "proved" && record.proof.credentialId === token.credentialId)) {
        fail("a token was returned whose credential is not proved on a live record");
      }
      const identity = provider.truth(token.accessToken);
      if (identity.active && identity.accountId !== "acct-1") fail("a token of another account was returned");
      if (token.expiresAt !== null && token.expiresAt <= clock.t) fail("an expired token was returned");
    });
  };
  const operations: Record<string, () => void> = {
    accessToken: tokenOp,
    verify: () => run("verify", () => handle("tenant-a").verify()),
    runSync: () => run("runSync", () => handle("tenant-a").runSync({ sink: sink.sink, budget: { backoffMs: 10 } })),
    reconnect: () =>
      run("reconnect", () => connect("tenant-a", "acct-1"), (value) => {
        const result = value as Awaited<ReturnType<typeof connect>>;
        if (result.status === "connected") expectGrant = { grantRevision: result.grantRevision, accountId: "acct-1" };
      }),
    disconnect: () => run("disconnect", () => handle("tenant-a").disconnect()),
    purge: () =>
      run("purge", () => handle("tenant-a").purge({ purgeResources: sink.purgeResources }), (value) => {
        if ((value as { status: string }).status === "purged") purged = true;
      }),
    intake: () =>
      run("intake", () =>
        connections.intake({ endpointId: "ep-a", request: provider.signWebhook({ secret: "secret-a", url: "https://app.test/hooks/ep-a", deliveryId: `d-${Math.floor(random() * 3)}`, signedAt: clock.t, events: [{ accountId: "acct-1", hint: "x" }] }) }),
      ),
  };
  const common = ["accessToken", "accessToken", "accessToken", "verify", "runSync", "runSync", "reconnect", "intake"];
  const names = Array.from({ length: 3 + Math.floor(random() * 3) }, () => pick(random() < 0.25 ? ["disconnect", "purge", ...common] : common));

  gated = true;
  for (const name of names) operations[name]!();
  let late = random() < 0.5 ? pick(["accessToken", "disconnect", "purge", "runSync", "verify"]) : null;
  let idle = 0;
  for (let step = 0; pending > 0; step += 1) {
    if (step > 20_000) {
      fail("did not finish in 20000 steps");
      break;
    }
    await settle();
    if (waiting.length === 0) {
      idle += 1;
      if (idle > 100 && pending > 0) {
        fail("operations are stuck with nothing to resume");
        break;
      }
      continue;
    }
    idle = 0;
    if (random() < 0.12) clock.t += pick([1, 1000, 30_000, 61_000, 6 * 60_000, 61 * 60_000]);
    if (late && random() < 0.05) {
      operations[late]!();
      late = null;
    }
    const next = waiting.splice(Math.floor(random() * waiting.length), 1)[0]!;
    trace.push(next.label);
    next.resume();
    await settle();
    check();
    if (failures.length > 0) break;
  }
  gated = false;
  for (const stuck of waiting.splice(0)) stuck.resume();
  await settle();
  if (failures.length === 0 && purged && sink.ids(keyA).length > 0) fail("resources remain after a purge");
  return failures;
}

describe("interleavings", () => {
  it(`holds its invariants across ${SEEDS} seeded schedules of concurrent operations`, async () => {
    const failures: string[] = [];
    for (let seed = 1; seed <= SEEDS && failures.length < 3; seed += 1) failures.push(...(await explore(seed)));
    expect(failures).toEqual([]);
  }, 600_000);
});
