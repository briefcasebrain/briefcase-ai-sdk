import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { ExecutionAttempt, PreparedEvent, ReceiptClient, currentAttempt } from "../src/receipts.js";
import { startRecord } from "../src/record.js";

const wire: Record<string, unknown>[] = JSON.parse(readFileSync(
  new URL("../../../tests/fixtures/workflow_events_v1.json", import.meta.url), "utf8"));

describe("execution receipts", () => {
  it("reads all shared event kinds after a restart", () => {
    for (const event of wire) expect(new PreparedEvent(JSON.stringify(event)).toObject()).toEqual(event);
  });
  it("separates a new execution from a repeated delivery", () => {
    const [a, b] = [ExecutionAttempt.start("workflow", "step"), ExecutionAttempt.start("workflow", "step")] as const;
    const first = a.artifact("report", "edition", Buffer.from("same"), { kind: "result" });
    const second = b.artifact("report", "edition", Buffer.from("same"), { kind: "result" });
    expect(first.toObject().sha256).toBe(second.toObject().sha256);
    for (const key of ["receipt_id", "attempt_id", "event_id"]) expect(first.toObject()[key]).not.toBe(second.toObject()[key]);
    expect(new PreparedEvent(first.payload).payload).toBe(first.payload);
    const offer = a.offer("recipient");
    expect(ExecutionAttempt.acknowledge(offer).toObject().handoff_id).toBe(offer.toObject().handoff_id);
    expect(() => a.prepare("attempt", { expected_generation: false })).toThrow();
    expect(() => a.prepare("attempt", { expected_generation: 0, producer: "untrusted" })).toThrow();
    expect(() => ExecutionAttempt.acknowledge(first)).toThrow();
  });
  it("isolates concurrent attempts and preserves legacy capture", async () => {
    const attempts = [ExecutionAttempt.start("first", "job"), ExecutionAttempt.start("second", "job")];
    const results = await Promise.all(attempts.map(attempt => attempt.activate(async () => {
      await new Promise(resolve => setImmediate(resolve));
      expect(currentAttempt()).toBe(attempt);
      return startRecord("call", "task", undefined).record;
    })));
    expect(results.map(r => r.attempt_id)).toEqual(attempts.map(a => a.attempt_id));
    expect(startRecord("call", "legacy", undefined).record).not.toHaveProperty("attempt_id");
    expect(currentAttempt()).toBeUndefined();
  });
  it("restricts credentials to the configured origin", () => {
    expect(() => new ReceiptClient("http://example.org", "token")).toThrow();
    expect(() => new ReceiptClient("https://key@test.invalid", "token")).toThrow();
  });
});

it("preserves sender, receiver and verifier evidence from HTTP", async () => {
  const { createServer } = await import("node:http");
  const sent: [string, string, string, string][] = [];
  const server = createServer(async (req, res) => {
    const chunks: Buffer[] = [];
    for await (const chunk of req) chunks.push(Buffer.from(chunk));
    sent.push([req.method!, req.url!, req.headers.authorization!, Buffer.concat(chunks).toString()]);
    if (req.url?.endsWith("redirect")) { res.writeHead(302, { Location: "/unexpected" }); }
    else if (req.url?.endsWith("missing") || req.url?.endsWith("foreign")) res.writeHead(404);
    res.end(JSON.stringify({ producer_report: null, engine_receipt: { receipt_id: "original" } }));
  });
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  try {
    const addr = server.address();
    if (!addr || typeof addr === "string") throw new Error("invalid test address");
    const client = new ReceiptClient("http://127.0.0.1:" + addr.port, "test-only");
    const data = Buffer.from("stored");
    const event = ExecutionAttempt.start("one", "step").artifact("report", "r1", data);
    await client.putObject("report", "r1", data);
    await client.send(event);
    await client.send(new PreparedEvent(event.payload));
    expect(sent[1]).toEqual(sent[2]);
    expect((await client.lookup("original")).producer_report).toBeNull();
    await client.verify("original");
    for (const id of ["missing", "foreign", "redirect"]) {
      await expect(client.lookup(id)).rejects.toMatchObject({ status: id === "redirect" ? 302 : 404 });
    }
    expect(sent).toHaveLength(8);
    expect(sent[0]).toEqual(["PUT", "/v1/evidence-objects/report/r1", "Bearer test-only", "stored"]);
    expect(sent[3]?.[1]).toBe("/v1/execution-receipts/original");
    expect(sent[4]?.[1]).toBe("/v1/execution-receipts/original/verify");
  } finally {
    server.closeAllConnections();
    await new Promise<void>(resolve => server.close(() => resolve()));
  }
});


it("binds approval to the exact inspected bytes and evidence", async () => {
  const { createHash } = await import("node:crypto");
  const event = wire.find(value => value.kind === "approval")!;
  const manifest = { version: 1, selection_event_id: event.selection_event_id, evidence: event.evidence };
  const attempt = ExecutionAttempt.fromEvent(new PreparedEvent(JSON.stringify(event)));
  for (const raw of ["1.0000000000000001", "1e0", "1.0", "2"]) {
    const bytes = Buffer.from(JSON.stringify(manifest).replace('"version":1', '"version":' + raw));
    expect(() => attempt.approveReport("report", "edition-B", bytes, 3)).toThrow();
  }
  const raw = JSON.stringify(manifest);
  const nested = raw.replace('"evidence":[{', '"evidence":[{"version":1.0,');
  expect(nested).not.toBe(raw);
  expect(() => attempt.approveReport("report", "edition-B", Buffer.from(nested), 3)).toThrow("Unknown workflow event field");
  expect(() => attempt.approveReport("report", "edition-B", Buffer.from(raw, "utf16le"), 3)).toThrow();
  const bom = Buffer.concat([Buffer.from([0xef, 0xbb, 0xbf]), Buffer.from(raw)]);
  expect(attempt.approveReport("report", "edition-B", bom, 3).toObject().report_sha256)
    .toBe(createHash("sha256").update(bom).digest("hex"));
  for (const indent of [0, 2]) {
    const bytes = Buffer.from(JSON.stringify(manifest, null, indent));
    const approval = attempt.approveReport("report", "edition-B", bytes, 3).toObject();
    expect(approval.report_sha256).toBe(createHash("sha256").update(bytes).digest("hex"));
    expect(approval.evidence).toEqual(event.evidence);
  }
});

it("retains foreign payload bytes and rejects fractional JSON numbers before rounding", () => {
  const incoming = JSON.stringify(wire[0], null, 2) + "\n";
  expect(new PreparedEvent(incoming).payload).toBe(incoming);
  const invalid = incoming.replace('"expected_generation": 1', '"expected_generation": 9007199254740990.5');
  expect(() => new PreparedEvent(invalid)).toThrow();
});

it("dispatches the unchanged saved body after either runtime restores the other's event", async () => {
  const { createServer } = await import("node:http");
  const { spawn } = await import("node:child_process");
  const { fileURLToPath } = await import("node:url");
  const seen: string[] = [];
  const server = createServer(async (req, res) => {
    const chunks: Buffer[] = [];
    for await (const chunk of req) chunks.push(Buffer.from(chunk));
    seen.push(Buffer.concat(chunks).toString("utf8"));
    res.end("{}");
  });
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  try {
    const addr = server.address();
    if (!addr || typeof addr === "string") throw new Error("invalid test address");
    const origin = "http://127.0.0.1:" + addr.port;
    const client = new ReceiptClient(origin, "test-only");
    const local = ExecutionAttempt.start("workflow", "step").artifact("report", "r1", Buffer.from("hello"));
    await client.send(local);
    const python = spawn("python3", ["-c", [
      "import sys",
      "from briefcase.correlation import ExecutionAttempt, PreparedEvent, ReceiptClient",
      "client = ReceiptClient(sys.argv[1], 'test-only')",
      "client.send(PreparedEvent(sys.stdin.read()))",
      "event = ExecutionAttempt.start('workflow', 'step').artifact('report', 'r1', b'hello')",
      "client.send(event)",
      "sys.stdout.write(event.payload)",
    ].join("\n"), origin], { cwd: fileURLToPath(new URL("../../../", import.meta.url)) });
    let output = "", error = "";
    python.stdout.on("data", x => { output += x; });
    python.stderr.on("data", x => { error += x; });
    const done = new Promise<number | null>((resolve, reject) => {
      python.once("error", reject);
      python.once("close", resolve);
    });
    python.stdin.end(local.payload);
    expect(await done, error).toBe(0);
    await client.send(new PreparedEvent(output));
    expect(seen).toEqual([local.payload, local.payload, output, output]);
  } finally {
    server.closeAllConnections();
    await new Promise<void>(resolve => server.close(() => resolve()));
  }
});

it("rejects report numbers and service replies that cannot be represented exactly as sent", async () => {
  const event = wire.find(value => value.kind === "approval")!;
  const evidence = (event.evidence as Record<string, unknown>[]).map((row, index) => index ? row : { ...row, attempt_id: "OVERFLOW" });
  const raw = JSON.stringify({ version: 1, selection_event_id: event.selection_event_id, evidence }).replace('"OVERFLOW"', "1e400");
  expect(raw).toContain("1e400");
  const attempt = ExecutionAttempt.fromEvent(new PreparedEvent(JSON.stringify(event)));
  expect(() => attempt.approveReport("report", "edition-B", Buffer.from(raw), 3)).toThrow();

  const { createServer } = await import("node:http");
  const server = createServer((_req, res) => {
    res.end(Buffer.concat([Buffer.from('{"producer_report":{"attempt_id":"'), Buffer.from([0xff]), Buffer.from('"}}')]));
  });
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  try {
    const addr = server.address();
    if (!addr || typeof addr === "string") throw new Error("invalid test address");
    await expect(new ReceiptClient("http://127.0.0.1:" + addr.port, "test-only").lookup("original")).rejects.toThrow();
  } finally {
    await new Promise(resolve => server.close(resolve));
  }
});

const jsonCases: { name: string; surface: string; hex: string; accept: boolean }[] = JSON.parse(readFileSync(
  new URL("../../../tests/fixtures/receipt_json_v1.json", import.meta.url), "utf8"));

for (const testCase of jsonCases) {
  it(`shared JSON case: ${testCase.name}`, async () => {
    const data = Buffer.from(testCase.hex, "hex");
    const row = wire.find(value => value.kind === "approval")!;
    const attempt = ExecutionAttempt.fromEvent(new PreparedEvent(JSON.stringify(row)));
    let run: () => unknown;
    let server: import("node:http").Server | undefined;
    if (testCase.surface === "report") run = () => attempt.approveReport("report", "edition-B", data, 3);
    else if (testCase.surface === "event") run = () => new PreparedEvent(data.toString("utf8"));
    else {
      const { createServer } = await import("node:http");
      server = createServer((_req, res) => res.end(data));
      await new Promise<void>(resolve => server!.listen(0, "127.0.0.1", resolve));
      const addr = server.address();
      if (!addr || typeof addr === "string") throw new Error("invalid test address");
      const client = new ReceiptClient("http://127.0.0.1:" + addr.port, "test-only");
      run = () => client.lookup("original");
    }
    try {
      const outcome = (async () => run())();
      if (testCase.accept) await expect(outcome).resolves.toBeDefined();
      else await expect(outcome).rejects.toThrow();
    } finally {
      if (server) await new Promise(resolve => server!.close(resolve));
    }
  });
}

it("rejects a detail number that JSON would turn into null", () => {
  const row = wire.find(value => value.kind === "approval")!;
  const attempt = ExecutionAttempt.fromEvent(new PreparedEvent(JSON.stringify(row)));
  const detail: Record<string, unknown> = { ...row };
  for (const key of ["version", "kind", "event_id", "workflow_id", "step_id", "attempt_id"]) delete detail[key];
  for (const bad of [NaN, Infinity, -Infinity]) {
    const evidence = (row.evidence as Record<string, unknown>[]).map((entry, index) => index ? entry : { ...entry, attempt_id: bad });
    expect(() => attempt.prepare("approval", { ...detail, evidence })).toThrow();
  }
  const hidden = (row.evidence as Record<string, unknown>[]).map((entry, index) => index ? entry : { ...entry, attempt_id: NaN });
  Object.defineProperty(hidden, "0", { enumerable: false });
  expect(() => attempt.prepare("approval", { ...detail, evidence: hidden })).toThrow();
  const boxed = (row.evidence as Record<string, unknown>[]).map((entry, index) => index ? entry : { ...entry, attempt_id: new Number(NaN) });
  expect(() => attempt.prepare("approval", { ...detail, evidence: boxed })).toThrow();
  const encoded = (row.evidence as Record<string, unknown>[]).map((entry, index) => index ? entry : { ...entry, attempt_id: { toJSON: () => NaN } });
  expect(() => attempt.prepare("approval", { ...detail, evidence: encoded })).toThrow();
  expect(attempt.prepare("approval", detail).toObject().evidence).toEqual(row.evidence);
});

it("accepts an 8000-deep reply and does not repeat supplied text in a JSON error", async () => {
  const depth = 8000;
  const body = Buffer.from('{"producer_report":null,"score":' + "[".repeat(depth) + "0" + "]".repeat(depth) + "}");
  const { createServer } = await import("node:http");
  const server = createServer((_req, res) => res.end(body));
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  try {
    const addr = server.address();
    if (!addr || typeof addr === "string") throw new Error("invalid test address");
    const result = await new ReceiptClient("http://127.0.0.1:" + addr.port, "test-only").lookup("original");
    let node: unknown = result.score;
    let seen = 0;
    while (Array.isArray(node)) {
      node = node[0];
      seen += 1;
    }
    expect(seen).toBe(depth);
    expect(node).toBe(0);
  } finally {
    await new Promise(resolve => server.close(resolve));
  }
  let message = "";
  try {
    new PreparedEvent('{"id":"DEMO","n":NaN}');
  } catch (error) {
    message = error instanceof Error ? error.message : String(error);
  }
  expect(message).not.toContain("DEMO");
  expect(message.length).toBeGreaterThan(0);
});

it("rejects a root version of 1.0 when an earlier integer key contains version 1", () => {
  const event = wire.find(value => value.kind === "approval")!;
  const attempt = ExecutionAttempt.fromEvent(new PreparedEvent(JSON.stringify(event)));
  const evidence = JSON.stringify(event.evidence);
  const raw = `{"version":1.0,"0":{"version":1},"selection_event_id":${JSON.stringify(event.selection_event_id)},"evidence":${evidence}}`;
  expect(() => attempt.approveReport("report", "edition-B", Buffer.from(raw), 3)).toThrow();
});
