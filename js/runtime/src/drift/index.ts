/**
 * Embedding drift between a baseline and a window of output embeddings: the
 * TypeScript port of `briefcase_core::embedding_drift`. Profiles and results
 * use the same JSON field names as the Rust kernel, and the shared vectors in
 * `tests/vectors/embedding_drift.json` pin both to the same numbers.
 *
 * - `buildProfile` keeps a centroid, the spread of squared distances from it,
 *   the top principal directions of the covariance (Lanczos with full
 *   reorthogonalization) and the mean variance in the other directions.
 * - `check` reports spread (total variance ratio, Welch z test) and shift (the
 *   centroid shift weighted by the inverse baseline covariance, over its value
 *   with no change; scaled chi-square p-value), plus the window records most
 *   aligned with the shift. A baseline with no variance is not scored.
 * - `validity` profiles the first records and checks the windows after them.
 */

export const PROFILE_VERSION = 1;
export const DEFAULT_COMPONENTS = 16;
/** Accepted range for the largest embedding value magnitude of a set. */
export const VALUE_RANGE: readonly [number, number] = [1e-30, 1e30];
/** Window records used to estimate the variance of the shift statistic. */
export const MOMENT_SAMPLE = 500;
const SEED_START = 0x9e3779b9;
const F64_MIN_POSITIVE = 2.2250738585072014e-308;

export interface SpreadMoments {
  mean: number;
  variance: number;
}

export interface Component {
  value: number;
  residual: number;
  direction: number[];
}

export interface EmbeddingProfile {
  version: number;
  n: number;
  dim: number;
  centroid: number[];
  spread: SpreadMoments;
  trace: number;
  components: Component[];
  tail_variance: number;
}

export interface EmbeddingThresholds {
  min_n: number;
  alpha: number;
  spread_change: number;
  shift_ratio: number;
  top: number;
}

export const DEFAULT_THRESHOLDS: Readonly<EmbeddingThresholds> = Object.freeze({
  min_n: 30,
  alpha: 0.01,
  spread_change: 0.25,
  shift_ratio: 1.5,
  top: 5,
});

export type SignalState = "ok" | "attention" | "insufficient_data";

export interface SpreadResult {
  state: SignalState;
  baseline_trace: number;
  window_trace: number;
  ratio: number;
  z: number;
  p_value: number;
}

export interface Aligned {
  index: number;
  score: number;
}

export interface ShiftResult {
  state: SignalState;
  ratio: number;
  threshold: number;
  statistic: number;
  scale: number;
  df: number;
  p_value: number;
  rare_share: number;
  aligned: Aligned[];
}

export interface EmbeddingCheck {
  n_baseline: number;
  n_window: number;
  spread: SpreadResult;
  shift: ShiftResult;
}

export interface WindowVerdict {
  start: number;
  end: number;
  spread: SignalState;
  shift: SignalState;
}

/** Inspect this error when the embedding profile or comparison window is invalid. */
export class EmbeddingDriftError extends Error {
  override name = "EmbeddingDriftError";
}

// -- deterministic numbers ---------------------------------------------------

function xorshift32(seed: number): () => number {
  let x = seed >>> 0;
  return () => {
    x = (x ^ (x << 13)) >>> 0;
    x = (x ^ (x >>> 17)) >>> 0;
    x = (x ^ (x << 5)) >>> 0;
    return x / 4294967296 - 0.5;
  };
}

function dot(a: readonly number[], b: readonly number[]): number {
  let s = 0;
  for (let i = 0; i < a.length; i++) s += a[i]! * b[i]!;
  return s;
}

function norm(a: readonly number[]): number {
  return Math.sqrt(dot(a, a));
}

function lnGamma(x: number): number {
  const G = [
    0.9999999999998099, 676.5203681218851, -1259.1392167224028, 771.3234287776531,
    -176.6150291621406, 12.507343278686905, -0.13857109526572012, 9.984369578019572e-6,
    1.5056327351493116e-7,
  ];
  if (x < 0.5) return Math.log(Math.PI / Math.sin(Math.PI * x)) - lnGamma(1 - x);
  const y = x - 1;
  let a = G[0]!;
  const t = y + 7.5;
  for (let i = 1; i < 9; i++) a += G[i]! / (y + i);
  return 0.5 * Math.log(2 * Math.PI) + (y + 0.5) * Math.log(t) - t + Math.log(a);
}

/** Regularized upper incomplete gamma Q(a, x). */
function gammaincc(a: number, x: number): number {
  if (x <= 0) return 1;
  if (x === Infinity) return 0;
  const logPrefix = -x + a * Math.log(x) - lnGamma(a);
  if (x < a + 1) {
    let ap = a;
    let term = 1 / a;
    let total = term;
    for (let i = 0; i < 1000; i++) {
      ap += 1;
      term *= x / ap;
      total += term;
      if (Math.abs(term) < Math.abs(total) * 1e-15) break;
    }
    return Math.max(1 - total * Math.exp(logPrefix), 0);
  }
  const tiny = 1e-300;
  let b = x + 1 - a;
  let c = 1 / tiny;
  let d = 1 / b;
  let h = d;
  for (let i = 1; i < 1000; i++) {
    const an = -i * (i - a);
    b += 2;
    d = an * d + b;
    if (Math.abs(d) < tiny) d = tiny;
    c = b + an / c;
    if (Math.abs(c) < tiny) c = tiny;
    d = 1 / d;
    const delta = d * c;
    h *= delta;
    if (Math.abs(delta - 1) < 1e-15) break;
  }
  return Math.min(Math.exp(logPrefix) * h, 1);
}

const chi2Sf = (stat: number, df: number) => gammaincc(df / 2, stat / 2);
const normalTwoSided = (z: number) => gammaincc(0.5, (z * z) / 2);

// -- linear algebra ----------------------------------------------------------

function validate(vectors: readonly (readonly number[])[]): number {
  if (vectors.length === 0) throw new EmbeddingDriftError("needs at least 3 vectors, got 0");
  const dim = vectors[0]!.length;
  if (dim === 0) throw new EmbeddingDriftError("vectors must be non-empty");
  // Index loops, so holes in sparse arrays are checked rather than skipped.
  for (let index = 0; index < vectors.length; index++) {
    const v = vectors[index];
    if (!Array.isArray(v) || v.length !== dim) {
      throw new EmbeddingDriftError(
        `vector ${index} has ${Array.isArray(v) ? v.length : 0} dimensions, expected ${dim}`,
      );
    }
    for (let i = 0; i < dim; i++) {
      const x: unknown = v[i];
      if (typeof x !== "number" || !Number.isFinite(x)) {
        throw new EmbeddingDriftError(`vector ${index} holds a value that is not finite`);
      }
    }
  }
  let largest = 0;
  for (const v of vectors) for (const x of v) largest = Math.max(largest, Math.abs(x));
  if (largest !== 0 && (largest < VALUE_RANGE[0] || largest > VALUE_RANGE[1])) {
    throw new EmbeddingDriftError(
      `the largest embedding value magnitude, ${largest.toExponential()}, is outside 1e-30..1e30; rescale the vectors`,
    );
  }
  return dim;
}

/**
 * Column means by compensated (Neumaier) summation, so the rounding error does
 * not grow with the number of rows or depend on their order.
 */
function mean(vectors: readonly (readonly number[])[], dim: number): number[] {
  const sum = new Array<number>(dim).fill(0);
  const carry = new Array<number>(dim).fill(0);
  for (const v of vectors) {
    for (let i = 0; i < dim; i++) {
      const s = sum[i]!;
      const x = v[i]!;
      const t = s + x;
      carry[i]! += Math.abs(s) >= Math.abs(x) ? s - t + x : x - t + s;
      sum[i] = t;
    }
  }
  return sum.map((s, i) => (s + carry[i]!) / vectors.length);
}

/** Squared distances scaled by n / (n - 1), so their mean is the total variance whatever the sample size. */
function unbiased(distances: readonly number[]): number[] {
  const n = distances.length;
  const scale = n > 1 ? n / (n - 1) : 1;
  return distances.map((d) => d * scale);
}

/** sqrt(a^2 + b^2) without under- or overflow, written out to match the Rust kernel bit for bit. */
function hypot(a: number, b: number): number {
  const x = Math.abs(a);
  const y = Math.abs(b);
  const big = x >= y ? x : y;
  const small = x >= y ? y : x;
  if (big === 0 || big === Infinity) return big;
  const r = small / big;
  return big * Math.sqrt(1 + r * r);
}

/** Sum by compensated (Neumaier) summation. */
function sumCompensated(values: Iterable<number>): number {
  let sum = 0;
  let carry = 0;
  for (const x of values) {
    const t = sum + x;
    carry += Math.abs(sum) >= Math.abs(x) ? sum - t + x : x - t + sum;
    sum = t;
  }
  return sum + carry;
}

function moments(values: readonly number[]): SpreadMoments {
  const n = values.length;
  const m = sumCompensated(values) / n;
  const s = sumCompensated(values.map((v) => (v - m) * (v - m)));
  return { mean: m, variance: n > 1 ? s / (n - 1) : 0 };
}

function center(vectors: readonly (readonly number[])[], centroid: readonly number[]): number[][] {
  return vectors.map((v) => v.map((x, i) => x - centroid[i]!));
}

function covarianceTimes(rows: readonly number[][], dim: number, v: readonly number[]): number[] {
  const out = new Array<number>(dim).fill(0);
  for (const row of rows) {
    const y = dot(row, v);
    for (let i = 0; i < dim; i++) out[i]! += row[i]! * y;
  }
  const scale = rows.length - 1;
  return out.map((x) => x / scale);
}

/** EISPACK tql2 (as in JAMA): eigenvalues ascending, eigenvectors as columns. */
function tridiagonalEigen(diag: readonly number[], off: readonly number[]): [number[], number[][]] {
  const n = diag.length;
  const d = diag.slice();
  const e = new Array<number>(n).fill(0);
  for (let i = 0; i < off.length; i++) e[i] = off[i]!;
  const v: number[][] = Array.from({ length: n }, (_, i) =>
    Array.from({ length: n }, (_, j) => (i === j ? 1 : 0)),
  );
  let f = 0;
  let tst1 = 0;
  const eps = Number.EPSILON;
  for (let l = 0; l < n; l++) {
    tst1 = Math.max(tst1, Math.abs(d[l]!) + Math.abs(e[l]!));
    let m = l;
    while (m < n) {
      if (Math.abs(e[m]!) <= eps * tst1) break;
      m++;
    }
    if (m > l) {
      for (;;) {
        let g = d[l]!;
        let p = (d[l + 1]! - g) / (2 * e[l]!);
        let r = hypot(p, 1);
        if (p < 0) r = -r;
        d[l] = e[l]! / (p + r);
        d[l + 1] = e[l]! * (p + r);
        const dl1 = d[l + 1]!;
        let h = g - d[l]!;
        for (let i = l + 2; i < n; i++) d[i]! -= h;
        f += h;
        p = d[m]!;
        let c = 1;
        let c2 = c;
        let c3 = c;
        const el1 = e[l + 1]!;
        let s = 0;
        let s2 = 0;
        for (let i = m - 1; i >= l; i--) {
          c3 = c2;
          c2 = c;
          s2 = s;
          g = c * e[i]!;
          h = c * p;
          r = hypot(p, e[i]!);
          e[i + 1] = s * r;
          s = e[i]! / r;
          c = p / r;
          p = c * d[i]! - s * g;
          d[i + 1] = h + s * (c * g + s * d[i]!);
          for (const row of v) {
            const hh = row[i + 1]!;
            row[i + 1] = s * row[i]! + c * hh;
            row[i] = c * row[i]! - s * hh;
          }
        }
        p = (-s * s2 * c3 * el1 * e[l]!) / dl1;
        e[l] = s * p;
        d[l] = c * p;
        if (Math.abs(e[l]!) <= eps * tst1) break;
      }
    }
    d[l] = d[l]! + f;
    e[l] = 0;
  }
  for (let i = 0; i < n - 1; i++) {
    let k = i;
    for (let j = i + 1; j < n; j++) if (d[j]! < d[k]!) k = j;
    if (k !== i) {
      [d[i], d[k]] = [d[k]!, d[i]!];
      for (const row of v) [row[i], row[k]] = [row[k]!, row[i]!];
    }
  }
  return [d, v];
}

function orthogonalize(z: number[], basis: readonly number[][]): void {
  for (let pass = 0; pass < 2; pass++) {
    for (const b of basis) {
      const c = dot(b, z);
      for (let i = 0; i < z.length; i++) z[i]! -= c * b[i]!;
    }
  }
}

/** The power of two that brings `largest` to [1, 2); 1 for zero. */
function pow2Scale(largest: number): number {
  if (largest === 0 || !Number.isFinite(largest)) return 1;
  const view = new DataView(new ArrayBuffer(8));
  view.setFloat64(0, largest);
  const exponent = Math.min(Math.max(((view.getUint16(0) >>> 4) & 0x7ff) - 1023, -1022), 1022);
  view.setUint32(0, (1023 - exponent) << 20);
  view.setUint32(4, 0);
  return view.getFloat64(0);
}

/**
 * Top `k` covariance eigenpairs by Lanczos with full reorthogonalization, on
 * the rows scaled by a power of two (exact) so that no product under- or
 * overflows; values and residuals are scaled back.
 */
function principal(rows: readonly number[][], dim: number, k: number, trace: number): Component[] {
  let largest = 0;
  for (const r of rows) for (const x of r) largest = Math.max(largest, Math.abs(x));
  const s = pow2Scale(largest);
  const inv = 1 / s;
  return principalScaled(rows.map((r) => r.map((x) => x * s)), dim, k, trace * s * s).map((c) => ({
    value: c.value * inv * inv,
    residual: c.residual * inv * inv,
    direction: c.direction,
  }));
}

function principalScaled(rows: readonly number[][], dim: number, k: number, trace: number): Component[] {
  // Restarts let the run go past the data's rank.
  const steps = Math.min(dim, Math.max(3 * k, k + 20));
  if (steps === 0 || k === 0 || trace <= 0) return [];
  const rng = xorshift32(SEED_START);
  const q = Array.from({ length: dim }, () => rng());
  const qn = norm(q);
  const basis: number[][] = [q.map((x) => x / qn)];
  const alphas: number[] = [];
  const betas: number[] = [];
  for (let j = 0; j < steps; j++) {
    const z = covarianceTimes(rows, dim, basis[j]!);
    alphas.push(dot(basis[j]!, z));
    orthogonalize(z, basis);
    const beta = norm(z);
    if (j + 1 === steps) break;
    if (beta > 1e-12 * trace) {
      betas.push(beta);
      basis.push(z.map((x) => x / beta));
      continue;
    }
    // Invariant subspace found: restart from a fresh vector orthogonal to the
    // basis, so repeated eigenvalues get one direction each.
    const fresh = Array.from({ length: dim }, () => rng());
    orthogonalize(fresh, basis);
    const len = norm(fresh);
    if (len <= 1e-8) break;
    betas.push(0);
    basis.push(fresh.map((x) => x / len));
  }
  const m = alphas.length;
  const [values, vectors] = tridiagonalEigen(alphas, betas.slice(0, m - 1));
  const out: Component[] = [];
  for (let idx = m - 1; idx >= 0 && out.length < k; idx--) {
    const direction = new Array<number>(dim).fill(0);
    basis.forEach((b, row) => {
      const w = vectors[row]![idx]!;
      for (let i = 0; i < dim; i++) direction[i]! += w * b[i]!;
    });
    const len = norm(direction);
    for (let i = 0; i < dim; i++) direction[i] = direction[i]! / len;
    let big = 0;
    for (let i = 1; i < dim; i++) if (Math.abs(direction[i]!) > Math.abs(direction[big]!)) big = i;
    if (direction[big]! < 0) for (let i = 0; i < dim; i++) direction[i] = -direction[i]!;
    const value = Math.max(values[idx]!, 0);
    const cv = covarianceTimes(rows, dim, direction);
    let rr = 0;
    for (let i = 0; i < dim; i++) rr += (cv[i]! - value * direction[i]!) ** 2;
    out.push({ value, residual: Math.sqrt(rr), direction });
  }
  return out;
}

/** Whether a total variance is only rounding noise around `centroid`. */
function negligible(trace: number, centroid: readonly number[]): boolean {
  return (4 * Number.EPSILON) ** 2 * dot(centroid, centroid) >= trace;
}

function fmix32(h: number): number {
  h ^= h >>> 16;
  h = Math.imul(h, 0x85ebca6b);
  h ^= h >>> 13;
  h = Math.imul(h, 0xc2b2ae35);
  return (h ^ (h >>> 16)) >>> 0;
}

const bitsView = new DataView(new ArrayBuffer(8));

/** The low and high 32-bit words of each value's IEEE 754 bit pattern. */
function words(v: readonly number[]): Uint32Array {
  const out = new Uint32Array(v.length * 2);
  v.forEach((x, i) => {
    bitsView.setFloat64(0, x, true);
    out[2 * i] = bitsView.getUint32(0, true);
    out[2 * i + 1] = bitsView.getUint32(4, true);
  });
  return out;
}

function rowHash(w: Uint32Array): number {
  let h = 0x811c9dc5;
  for (const word of w) h = fmix32((h ^ word) >>> 0);
  return h;
}

/** Total order on rows by the bit patterns of their values (high word first). */
function cmpRows(a: Uint32Array, b: Uint32Array): number {
  for (let i = 0; i < a.length; i += 2) {
    if (a[i + 1] !== b[i + 1]) return a[i + 1]! < b[i + 1]! ? -1 : 1;
    if (a[i] !== b[i]) return a[i]! < b[i]! ? -1 : 1;
  }
  return 0;
}

/**
 * Indices of MOMENT_SAMPLE rows chosen by a hash of their values and of how
 * many identical rows came before (so repeated outputs are sampled at their
 * frequency). The choice does not depend on the order of the rows.
 */
function sampleByContent(raw: readonly (readonly number[])[]): number[] {
  const bits = raw.map(words);
  const hashes = bits.map(rowHash);
  const order = raw.map((_, i) => i);
  order.sort((a, b) => (hashes[a]! - hashes[b]!) || cmpRows(bits[a]!, bits[b]!));
  const keyed: [number, number][] = [];
  let occurrence = 0;
  order.forEach((i, pos) => {
    if (pos > 0) {
      const j = order[pos - 1]!;
      const same = hashes[i] === hashes[j] && cmpRows(bits[i]!, bits[j]!) === 0;
      occurrence = same ? occurrence + 1 : 0;
    }
    keyed.push([fmix32((hashes[i]! ^ fmix32((occurrence + SEED_START) >>> 0)) >>> 0), i]);
  });
  keyed.sort((a, b) => (a[0] - b[0]) || cmpRows(bits[a[1]]!, bits[b[1]]!));
  return keyed.slice(0, MOMENT_SAMPLE).map(([, i]) => i);
}

function tailFloor(profile: EmbeddingProfile): number {
  return Math.max(profile.tail_variance, (1e-8 * profile.trace) / profile.dim, F64_MIN_POSITIVE);
}

/**
 * A vector's projections on the components and its residual outside them.
 * Modified Gram-Schmidt, run twice.
 */
function split(profile: EmbeddingProfile, x: readonly number[]): [number[], number[]] {
  const proj = new Array<number>(profile.components.length).fill(0);
  const rest = x.slice();
  for (let pass = 0; pass < 2; pass++) {
    profile.components.forEach((c, k) => {
      const q = dot(c.direction, rest);
      proj[k]! += q;
      for (let i = 0; i < rest.length; i++) rest[i]! -= q * c.direction[i]!;
    });
  }
  return [proj, rest];
}

/** Weighted squared shift `s' W s` and the share of it outside the components. */
function weightedShift(profile: EmbeddingProfile, shift: readonly number[]): [number, number] {
  const floor = tailFloor(profile);
  const [proj, rest] = split(profile, shift);
  let principalPart = 0;
  profile.components.forEach((c, k) => {
    principalPart += (proj[k]! * proj[k]!) / Math.max(c.value, floor);
  });
  const tailPart = profile.dim > profile.components.length ? dot(rest, rest) / floor : 0;
  const total = principalPart + tailPart;
  return [total, total > 0 ? tailPart / total : 0];
}

/**
 * `a' W b` for the profile's weight matrix W, given each vector's projections
 * on the components and its residual outside them (from `split`).
 */
function weightedInner(
  profile: EmbeddingProfile,
  floor: number,
  pa: readonly number[],
  ra: readonly number[],
  pb: readonly number[],
  rb: readonly number[],
): number {
  let principalPart = 0;
  profile.components.forEach((c, i) => {
    principalPart += (pa[i]! * pb[i]!) / Math.max(c.value, floor);
  });
  if (profile.components.length >= profile.dim) return principalPart;
  return principalPart + dot(ra, rb) / floor;
}

function baselineMoments(profile: EmbeddingProfile, floor: number): [number, number] {
  let first = 0;
  let second = 0;
  for (const c of profile.components) {
    const r = c.value / Math.max(c.value, floor);
    first += r;
    second += r * r;
  }
  const tailDims = Math.max(profile.dim - profile.components.length, 0);
  const r = profile.tail_variance / floor;
  return [first + tailDims * r, second + tailDims * r * r];
}

function windowMoments(
  profile: EmbeddingProfile,
  rows: readonly number[][],
  vectors: readonly (readonly number[])[],
): [number, number] {
  const floor = tailFloor(profile);
  const dim = profile.dim;
  const all = rows.length;
  // tr((W S)^2) exactly over every row when that costs no more than the sampled
  // form (m x m Gram for a small window, else the d x d sum of y y' with
  // y = W^(1/2) x); beyond that, MOMENT_SAMPLE rows chosen by content.
  let m: number;
  let first = 0;
  let sumSq = 0;
  if (all <= MOMENT_SAMPLE || all * dim > MOMENT_SAMPLE * MOMENT_SAMPLE) {
    const used = all <= MOMENT_SAMPLE ? rows : sampleByContent(vectors).map((i) => rows[i]!);
    const parts = used.map((r) => split(profile, r));
    for (const [p, r] of parts) first += weightedInner(profile, floor, p, r, p, r);
    for (const [pi, ri] of parts) {
      for (const [pj, rj] of parts) {
        const g = weightedInner(profile, floor, pi, ri, pj, rj);
        sumSq += g * g;
      }
    }
    m = parts.length;
  } else {
    const tail = profile.components.length < dim;
    const rootFloor = Math.sqrt(floor);
    const gram = new Array<number>(dim * dim).fill(0);
    for (const row of rows) {
      const [p, r] = split(profile, row);
      const y = tail ? r.map((x) => x / rootFloor) : new Array<number>(dim).fill(0);
      profile.components.forEach((c, k) => {
        const coef = p[k]! / Math.sqrt(Math.max(c.value, floor));
        for (let i = 0; i < dim; i++) y[i]! += coef * c.direction[i]!;
      });
      for (let i = 0; i < dim; i++) for (let j = 0; j < dim; j++) gram[i * dim + j]! += y[i]! * y[j]!;
    }
    for (let i = 0; i < dim; i++) first += gram[i * dim + i]!;
    for (const g of gram) sumSq += g * g;
    m = all;
  }
  let fullFirst = first;
  if (m !== all) {
    fullFirst = 0;
    for (const row of rows) {
      const [p, r] = split(profile, row);
      fullFirst += weightedInner(profile, floor, p, r, p, r);
    }
  }
  const traceWc = fullFirst / (all - 1);
  const raw = sumSq / ((m - 1) * (m - 1));
  const traceUsed = first / (m - 1);
  const second =
    m > 2 ? (((m - 1) * (m - 1)) / ((m - 2) * (m + 1))) * (raw - (traceUsed * traceUsed) / (m - 1)) : raw;
  return [traceWc, Math.max(second, (traceWc * traceWc) / dim)];
}

function count(name: string, value: number, min: number): void {
  if (!Number.isInteger(value) || value < min) {
    throw new EmbeddingDriftError(`${name} must be an integer of at least ${min}, got ${value}`);
  }
}

function validateThresholds(t: EmbeddingThresholds): void {
  const bad = (why: string) => new EmbeddingDriftError(`threshold out of range: ${why}`);
  const num = (x: unknown): x is number => typeof x === "number" && Number.isFinite(x);
  if (!(num(t.alpha) && t.alpha > 0 && t.alpha < 1)) throw bad(`alpha must be between 0 and 1, got ${t.alpha}`);
  if (!(num(t.spread_change) && t.spread_change >= 0)) {
    throw bad(`spread_change must be a finite number of at least 0, got ${t.spread_change}`);
  }
  if (!(num(t.shift_ratio) && t.shift_ratio >= 0)) {
    throw bad(`shift_ratio must be a finite number of at least 0, got ${t.shift_ratio}`);
  }
}

function validateProfile(profile: EmbeddingProfile): void {
  const bad = (why: string) => new EmbeddingDriftError(`profile is inconsistent: ${why}`);
  if (!Number.isInteger(profile.dim) || profile.dim < 1 || profile.centroid.length !== profile.dim) {
    throw bad(`centroid has ${profile.centroid.length} entries for dim ${profile.dim}`);
  }
  if (!Number.isInteger(profile.n) || profile.n < 3) throw bad(`n is ${profile.n}`);
  if (profile.components.length > profile.dim) {
    throw bad(`${profile.components.length} components for dim ${profile.dim}`);
  }
  for (let i = 0; i < profile.components.length; i++) {
    const c = profile.components[i];
    if (!c || !Array.isArray(c.direction) || c.direction.length !== profile.dim) {
      throw bad(`component ${i} has ${c?.direction?.length ?? 0} entries for dim ${profile.dim}`);
    }
  }
  const scalars = [profile.trace, profile.tail_variance, profile.spread.mean, profile.spread.variance];
  // Index loops, so holes in sparse arrays are checked rather than skipped.
  const allFinite = (xs: readonly number[]) => {
    for (let i = 0; i < xs.length; i++) if (!Number.isFinite(xs[i])) return false;
    return true;
  };
  const finite =
    allFinite(scalars) &&
    allFinite(profile.centroid) &&
    profile.components.every((c) => Number.isFinite(c.value) && allFinite(c.direction));
  if (!finite) throw bad("a value is not finite");
}

// -- public API --------------------------------------------------------------

/** Summarize baseline `vectors`, keeping `components` principal directions. */
export function buildProfile(
  vectors: readonly (readonly number[])[],
  components: number = DEFAULT_COMPONENTS,
): EmbeddingProfile {
  count("components", components, 0);
  const dim = validate(vectors);
  if (vectors.length < 3) {
    throw new EmbeddingDriftError(`needs at least 3 vectors, got ${vectors.length}`);
  }
  const centroid = mean(vectors, dim);
  const rows = center(vectors, centroid);
  const distances = rows.map((r) => dot(r, r));
  const spread = moments(unbiased(distances));
  let trace = 0;
  for (const d of distances) trace += d;
  trace /= vectors.length - 1;
  const comps = principal(rows, dim, Math.min(components, dim), trace);
  let kept = 0;
  for (const c of comps) kept += c.value;
  const tailDims = dim - comps.length;
  const tailTrace = Math.max(trace - kept, 0);
  return {
    version: PROFILE_VERSION,
    n: vectors.length,
    dim,
    centroid,
    spread,
    trace,
    components: comps,
    tail_variance: tailDims > 0 ? tailTrace / tailDims : 0,
  };
}

/** Compare window `vectors` with `profile`. */
export function check(
  profile: EmbeddingProfile,
  vectors: readonly (readonly number[])[],
  thresholds: Partial<EmbeddingThresholds> = {},
): EmbeddingCheck {
  const t: EmbeddingThresholds = { ...DEFAULT_THRESHOLDS, ...thresholds };
  if (profile.version !== PROFILE_VERSION) {
    throw new EmbeddingDriftError(`profile version ${profile.version} is not supported`);
  }
  count("min_n", t.min_n, 0);
  count("top", t.top, 0);
  validateProfile(profile);
  validateThresholds(t);
  const dim = validate(vectors);
  if (dim !== profile.dim) {
    throw new EmbeddingDriftError(`vector 0 has ${dim} dimensions, expected ${profile.dim}`);
  }
  const nb = profile.n;
  const nw = vectors.length;
  // A baseline whose variance is only rounding noise gives neither signal a scale.
  const degenerate = negligible(profile.trace, profile.centroid);
  const enough = nb >= t.min_n && nw >= t.min_n && nw >= 2 && !degenerate;
  const centroid = mean(vectors, dim);
  const rows = center(vectors, centroid);
  const distances = rows.map((r) => dot(r, r));
  const spread = moments(unbiased(distances));
  let windowTrace = 0;
  if (nw > 1) {
    for (const d of distances) windowTrace += d;
    windowTrace /= nw - 1;
  }
  const ratio = degenerate ? 0 : windowTrace / profile.trace;
  // Floored so that constant squared distances on both sides still test a difference.
  const se = Math.max(
    Math.sqrt(profile.spread.variance / nb + spread.variance / nw),
    1e-12 * Math.max(Math.abs(profile.spread.mean), Math.abs(spread.mean)),
  );
  const diff = spread.mean - profile.spread.mean;
  const z = se > 0 ? diff / se : diff !== 0 ? Math.sign(diff) * Number.MAX_VALUE : 0;
  const spreadP = normalTwoSided(z);
  const spreadState: SignalState = !enough
    ? "insufficient_data"
    : spreadP < t.alpha && Math.abs(ratio - 1) > t.spread_change
      ? "attention"
      : "ok";
  const spreadResult: SpreadResult = {
    state: spreadState,
    baseline_trace: profile.trace,
    window_trace: windowTrace,
    ratio,
    z,
    p_value: spreadP,
  };
  if (degenerate) {
    return {
      n_baseline: nb,
      n_window: nw,
      spread: spreadResult,
      shift: {
        state: "insufficient_data",
        ratio: 0,
        threshold: t.shift_ratio,
        statistic: 0,
        scale: 0,
        df: 0,
        p_value: 1,
        rare_share: 0,
        aligned: [],
      },
    };
  }

  const shift = centroid.map((w, i) => w - profile.centroid[i]!);
  const [weighted, rareShare] = weightedShift(profile, shift);
  const statistic = weighted;
  const floor = tailFloor(profile);
  const [windowW, windowW2] = windowMoments(profile, rows, vectors);
  // s has covariance C_b / nb + C_w / nw; C_b is taken as C_w scaled by the
  // trace ratio, or from the profile itself when the window has no variance.
  let sumW: number;
  let sumW2: number;
  if (windowW > 0 && !negligible(windowTrace, centroid)) {
    const f = profile.trace / windowTrace / nb + 1 / nw;
    sumW = windowW * f;
    sumW2 = windowW2 * f * f;
  } else {
    const [b1, b2] = baselineMoments(profile, floor);
    sumW = b1 / nb;
    sumW2 = b2 / (nb * nb);
  }
  let scale = 0;
  let df = 0;
  let pValue = 1;
  let shiftRatio = 0;
  const usable = sumW > 0 && sumW2 > 0 && Number.isFinite(sumW) && Number.isFinite(sumW2);
  if (usable) {
    scale = sumW2 / sumW;
    df = (sumW * sumW) / sumW2;
    pValue = chi2Sf(statistic / scale, df);
    shiftRatio = statistic / sumW;
  }
  const shiftState: SignalState = !enough || !usable
    ? "insufficient_data"
    : pValue < t.alpha && shiftRatio > t.shift_ratio
      ? "attention"
      : "ok";

  const [shiftProj, rest] = split(profile, shift);
  const tailWeight = profile.components.length >= dim ? 0 : 1 / floor;
  const w = rest.map((x) => x * tailWeight);
  profile.components.forEach((c, k) => {
    const coef = shiftProj[k]! / Math.max(c.value, floor);
    for (let i = 0; i < dim; i++) w[i]! += coef * c.direction[i]!;
  });
  const unit = Math.sqrt(dot(shift, w));
  let aligned: Aligned[] = [];
  if (unit > 0 && t.top > 0) {
    aligned = vectors.map((v, index) => {
      let s = 0;
      for (let i = 0; i < dim; i++) s += (v[i]! - profile.centroid[i]!) * w[i]!;
      return { index, score: s / unit };
    });
    aligned.sort((a, b) => (b.score > a.score ? 1 : b.score < a.score ? -1 : a.index - b.index));
    aligned = aligned.slice(0, t.top);
  }
  return {
    n_baseline: nb,
    n_window: nw,
    spread: spreadResult,
    shift: {
      state: shiftState,
      ratio: shiftRatio,
      threshold: t.shift_ratio,
      statistic,
      scale,
      df,
      p_value: pValue,
      rare_share: rareShare,
      aligned,
    },
  };
}

/** Profile the first `baselineN` vectors, then check consecutive windows of `windowN`. */
export function validity(
  vectors: readonly (readonly number[])[],
  baselineN: number,
  windowN: number,
  components: number = DEFAULT_COMPONENTS,
  thresholds: Partial<EmbeddingThresholds> = {},
): WindowVerdict[] {
  count("baselineN", baselineN, 3);
  count("windowN", windowN, 1);
  const t: EmbeddingThresholds = { ...DEFAULT_THRESHOLDS, ...thresholds };
  count("min_n", t.min_n, 0);
  count("top", t.top, 0);
  if (baselineN > vectors.length) {
    throw new EmbeddingDriftError(`needs at least 3 vectors, got ${vectors.length}`);
  }
  validateThresholds({ ...DEFAULT_THRESHOLDS, ...thresholds });
  const profile = buildProfile(vectors.slice(0, baselineN), components);
  const out: WindowVerdict[] = [];
  for (let start = baselineN; windowN > 0 && start + windowN <= vectors.length; start += windowN) {
    const result = check(profile, vectors.slice(start, start + windowN), thresholds);
    out.push({ start, end: start + windowN, spread: result.spread.state, shift: result.shift.state });
  }
  return out;
}
