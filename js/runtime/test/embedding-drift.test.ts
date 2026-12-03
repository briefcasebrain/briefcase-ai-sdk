import { readFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

import {
  buildProfile,
  check,
  EmbeddingDriftError,
  type EmbeddingCheck,
  type EmbeddingProfile,
  type EmbeddingThresholds,
  validity,
  type WindowVerdict,
} from "../src/drift/index.js";

interface CheckCase {
  name: string;
  components: number;
  baseline: number[][];
  window?: number[][];
  window_cycle?: number[][];
  window_n?: number;
  profile: EmbeddingProfile;
  check: EmbeddingCheck;
}

interface Vectors {
  thresholds: EmbeddingThresholds;
  checks: CheckCase[];
  validity: {
    components: number;
    baseline_n: number;
    window_n: number;
    vectors: number[][];
    windows: WindowVerdict[];
  };
}

// Generated from the Rust kernel by tests/vectors/embedding_drift_vectors.py;
// the Rust and Python suites check the same file.
const data = JSON.parse(
  readFileSync(new URL("../../../tests/vectors/embedding_drift.json", import.meta.url), "utf8"),
) as Vectors;

function windowOf(c: CheckCase): number[][] {
  if (c.window_cycle) return Array.from({ length: c.window_n! }, (_, i) => c.window_cycle![i % c.window_cycle!.length]!);
  return c.window!;
}

const RTOL = 1e-9;
const ATOL = 1e-12;

function differences(expected: unknown, actual: unknown, path = "$"): string[] {
  if (Array.isArray(expected)) {
    if (!Array.isArray(actual) || actual.length !== expected.length) return [`${path}: lengths differ`];
    return expected.flatMap((e, i) => differences(e, actual[i], `${path}[${i}]`));
  }
  if (typeof expected === "object" && expected !== null) {
    if (typeof actual !== "object" || actual === null) return [`${path}: not an object`];
    const e = expected as Record<string, unknown>;
    const a = actual as Record<string, unknown>;
    const keys = [...new Set([...Object.keys(e), ...Object.keys(a)])].sort();
    return keys.flatMap((k) => differences(e[k], a[k], `${path}.${k}`));
  }
  if (typeof expected === "number" && typeof actual === "number") {
    const ok = Math.abs(expected - actual) <= Math.max(RTOL * Math.max(Math.abs(expected), Math.abs(actual)), ATOL);
    return ok ? [] : [`${path}: expected ${expected}, got ${actual}`];
  }
  return Object.is(expected, actual) ? [] : [`${path}: expected ${String(expected)}, got ${String(actual)}`];
}

describe("embedding drift matches the Rust kernel", { timeout: 30_000 }, () => {
  it("covers every signal outcome", () => {
    const states = data.checks.flatMap((c) => [c.check.spread.state, c.check.shift.state]);
    expect(new Set(states)).toEqual(new Set(["ok", "attention", "insufficient_data"]));
    expect(data.checks.some((c) => c.check.spread.state === "insufficient_data")).toBe(true);
    expect(data.checks.some((c) => windowOf(c).length > 500)).toBe(true);
  });

  it.each(data.checks.map((c) => [c.name, c] as const))("profile and check for %s", (_name, c) => {
    const profile = buildProfile(c.baseline, c.components);
    expect(differences(c.profile, profile)).toEqual([]);
    expect(differences(c.check, check(c.profile, windowOf(c), data.thresholds))).toEqual([]);
  });

  it("validity windows", () => {
    const v = data.validity;
    expect(validity(v.vectors, v.baseline_n, v.window_n, v.components, data.thresholds)).toEqual(v.windows);
  });
});

describe("embedding drift input checks", { timeout: 30_000 }, () => {
  it("rejects too few, ragged, non-finite and mismatched vectors", () => {
    expect(() => buildProfile([[1, 2], [3, 4]])).toThrow(EmbeddingDriftError);
    expect(() => buildProfile([[1, 2], [3], [4, 5]])).toThrow(/vector 1 has 1 dimensions, expected 2/);
    expect(() => buildProfile([[1, 2], [3, Number.NaN], [4, 5]])).toThrow(/not finite/);
    const profile = buildProfile([[1, 0], [0, 1], [1, 1]]);
    expect(() => check(profile, [[1, 0, 0]])).toThrow(/expected 2/);
    expect(() => check({ ...profile, version: 2 }, [[1, 0]])).toThrow(/version 2/);
  });

  it("rejects inconsistent profiles and fractional counts", () => {
    const c = data.checks[0]!;
    const short = structuredClone(c.profile);
    short.components[0]!.direction.pop();
    expect(() => check(short, windowOf(c))).toThrow(/component 0 has 11 entries for dim 12/);
    expect(() => check({ ...c.profile, centroid: [...c.profile.centroid, 0] }, windowOf(c))).toThrow(
      /centroid has 13 entries/,
    );
    expect(() => check(c.profile, windowOf(c), { top: 1.5 })).toThrow(/top must be an integer/);
    expect(() => validity(windowOf(c), 3.5, 5)).toThrow(/baselineN must be an integer/);
    expect(() => validity(windowOf(c), 30, 0)).toThrow(/windowN must be an integer/);
    expect(() => validity([[1], [2], [3]], 3, 1, 1, { top: 1.5 })).toThrow(/top must be an integer/);
  });

  it("rejects holes in sparse arrays", () => {
    // eslint-disable-next-line no-sparse-arrays
    expect(() => buildProfile([new Array<number>(1), [1], [2]], 0)).toThrow(/not finite/);
  });

  it("rejects a profile with a hole in its centroid", () => {
    const vectors = Array.from({ length: 40 }, (_, i) => [1, i % 2]);
    const profile = buildProfile(vectors, 1);
    delete (profile.centroid as (number | undefined)[])[0];
    expect(() => check(profile, vectors)).toThrow(/not finite/);
  });

  it("rejects a profile with a hole in its components", () => {
    const corners = [[2, 1], [2, -1], [-2, 1], [-2, -1]];
    const vectors = Array.from({ length: 40 }, (_, i) => corners[i % 4]!);
    const profile = buildProfile(vectors, 2);
    delete (profile.components as unknown[])[0];
    expect(() => check(profile, vectors)).toThrow(/inconsistent/);
  });

  it("rejects thresholds out of range", () => {
    const vectors = Array.from({ length: 30 }, (_, i) => [i % 2 === 0 ? 1 : -1]);
    const profile = buildProfile(vectors, 1);
    const fromJson = JSON.parse(JSON.stringify({ spread_change: Infinity })) as Partial<EmbeddingThresholds>;
    for (const t of [{ alpha: -0.01 }, { alpha: 1.5 }, { spread_change: -1 }, { shift_ratio: NaN }, { shift_ratio: Infinity }, fromJson]) {
      expect(() => check(profile, vectors, t)).toThrow(/threshold/);
      expect(() => validity(vectors.slice(0, 3), 3, 2, 1, t)).toThrow(/threshold/);
    }
  });

  it("rejects values outside 1e-30..1e30 in magnitude", () => {
    expect(() => buildProfile([[1e-80], [-1e-80], [2e-80]])).toThrow(/outside 1e-30\.\.1e30/);
    expect(() => buildProfile([[1e31], [0], [1]])).toThrow(/outside/);
    expect(() => buildProfile([[0], [0], [0]])).not.toThrow();
  });

  it("treats rounding noise from many identical vectors as no variance", () => {
    const profile = buildProfile(Array.from({ length: 100_000 }, () => [0.1]), 1);
    expect(check(profile, Array.from({ length: 30 }, () => [0.1])).spread.state).toBe("insufficient_data");
  });

  it("keeps the shift p-value when unit embeddings are rotated", () => {
    const dim = 3072;
    const unit = (f: (i: number) => number) => {
      const v = Array.from({ length: dim }, (_, i) => f(i));
      const n = Math.sqrt(v.reduce((a, x) => a + x * x, 0));
      return v.map((x) => x / n);
    };
    const run = (u1: number[], u2: number[]) => {
      const pick = (count: number, n: number) => Array.from({ length: n }, (_, i) => (i < count ? u2 : u1));
      return check(buildProfile(pick(14, 200), 16), pick(30, 200)).shift.p_value;
    };
    const a = run(unit((i) => (i === 0 ? 1 : 0)), unit((i) => (i === 1 ? 1 : 0)));
    const b = run(unit((i) => (i % 2 === 0 ? 1 : -1)), unit((i) => (Math.floor(i / 2) % 2 === 0 ? 1 : -1)));
    expect(Math.abs(a - b)).toBeLessThanOrEqual(1e-6 * Math.max(a, b));
  });

  it("finishes on inputs whose squared terms are subnormal", () => {
    const p = buildProfile([[1, 0, 0], [1, 4e-81, -2e-81], [1, 2e-81, 4e-81]], 2);
    expect(p.components.every((c) => Number.isFinite(c.value) && Number.isFinite(c.residual))).toBe(true);
    const top = buildProfile([[1, 0, 0], [1, 4e-82, -2e-82], [1, 2e-82, 4e-82]], 2).components[0]!;
    expect(Math.abs(top.value - 1e-163)).toBeLessThanOrEqual(1e-6 * 1e-163);
    expect(top.residual).toBeLessThanOrEqual(1e-6 * top.value);
  });

  it("reports measured residuals", () => {
    const v = [1, -1].flatMap((s) => [[s * 1_000_000.000001, 0], [0, s * 1_000_000]]);
    const p = buildProfile(v, 2);
    for (const c of p.components) expect(Math.abs(c.residual - 0.5256307294365491)).toBeLessThan(1e-3);
  });

  it("does not let a large constant offset hide a spread change", () => {
    for (const offset of [1e13, 1e14]) {
      const base = Array.from({ length: 30 }, (_, i) => [offset, i % 2 === 0 ? 1 : -1]);
      const r = check(buildProfile(base, 1), base.map((v) => [v[0]!, 2 * v[1]!]));
      expect(r.spread.state).toBe("attention");
      expect(r.spread.ratio).toBeCloseTo(4, 6);
    }
  });

  it("gives the same shift for a window in any order", () => {
    const [t, r] = [1e-15, 1e-11];
    const quad = [[0.1 + t, r], [0.1 + t, -r], [0.1 - t, r], [0.1 - t, -r]];
    const rows = Array.from({ length: 1000 }, (_, i) => [...quad[i % 4]!, ...new Array<number>(249).fill(0)]);
    const p = buildProfile(rows, 2);
    const sorted = [...rows].sort((a, b) => a[0]! - b[0]! || a[1]! - b[1]!);
    const a = check(p, rows).shift;
    const b = check(p, sorted).shift;
    expect(a.state).toBe(b.state);
    expect(Math.abs(a.p_value - b.p_value)).toBeLessThanOrEqual(1e-6);
  });

  it("reads a large window with equal variance as no spread change", () => {
    const base = Array.from({ length: 64 }, (_, i) => [i % 2 === 0 ? 1 : -1, 0, 0]);
    // 1 + 1/64 + 1/4096 = (64/63) (262143/262144): equal unbiased variances.
    const v = [1, 0.125, 1 / 64];
    const window = Array.from({ length: 262_144 }, (_, i) => v.map((x) => (i % 2 === 0 ? x : -x)));
    expect(check(buildProfile(base, 1), window).spread.p_value).toBeGreaterThan(0.01);
  });

  it("does not score windows below min_n", () => {
    const c = data.checks[0]!;
    const result = check(c.profile, windowOf(c).slice(0, 10));
    expect(result.spread.state).toBe("insufficient_data");
    expect(result.shift.state).toBe("insufficient_data");
  });
});
