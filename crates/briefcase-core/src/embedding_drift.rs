//! Embedding drift between a baseline and a window of output embeddings.
//!
//! [`build_profile`] summarizes baseline vectors as a centroid, the spread of
//! squared distances from it, the top principal directions of their covariance
//! (Lanczos with full reorthogonalization) and the variance left in the other
//! directions. [`check`] compares a window against a profile with two signals:
//!
//! * **spread**: total variance of the window over the baseline's, with a Welch
//!   z test on the per-record squared distances (scaled by n / (n - 1)).
//! * **shift**: the centroid shift weighted by an approximate inverse baseline covariance
//!   (principal directions exactly, the rest by their mean variance), divided by
//!   the value expected with no change. The expectation and its spread come
//!   from the window's own covariance, which is independent of the weights; the
//!   baseline mean's share is the window's scaled by the ratio of total
//!   variances (exact when the two covariances are proportional). The ratio is
//!   about 1 with no change; the p-value uses a scaled chi-square
//!   (Satterthwaite) and is approximate. The window records most aligned with
//!   the shift are listed.
//!
//! Every computation is deterministic: the Lanczos start vector comes from a
//! fixed xorshift32 stream, so profiles are reproducible and
//! the TypeScript port in `@briefcase-ai/runtime` matches them to rounding
//! (`tests/vectors/embedding_drift.json`).

use serde::{Deserialize, Serialize};

/// Version of the profile layout written by [`build_profile`].
pub const PROFILE_VERSION: u32 = 1;
/// Principal directions kept by default.
pub const DEFAULT_COMPONENTS: usize = 16;
/// Largest magnitude accepted for an embedding value, and the smallest accepted
/// largest magnitude of a set: inside this range no sum of squares or fourth
/// powers overflows or underflows.
pub const VALUE_RANGE: (f64, f64) = (1e-30, 1e30);
/// Window records used to estimate the variance of the shift statistic.
pub const MOMENT_SAMPLE: usize = 500;
const SEED_START: u32 = 0x9E37_79B9;

/// Errors from building or checking an embedding profile.
#[derive(Debug, thiserror::Error, PartialEq)]
pub enum EmbeddingDriftError {
    #[error("needs at least 3 vectors, got {0}")]
    TooFew(usize),
    #[error("vectors must be non-empty")]
    EmptyVector,
    #[error("vector {index} has {got} dimensions, expected {expected}")]
    Ragged {
        index: usize,
        got: usize,
        expected: usize,
    },
    #[error("vector {0} holds a value that is not finite")]
    NotFinite(usize),
    #[error("profile version {0} is not supported")]
    Version(u32),
    #[error("profile is inconsistent: {0}")]
    InvalidProfile(String),
    #[error("window size must be at least 1")]
    EmptyWindow,
    #[error("threshold out of range: {0}")]
    InvalidThreshold(String),
    #[error(
        "the largest embedding value magnitude, {0:e}, is outside 1e-30..1e30; rescale the vectors"
    )]
    OutOfRange(f64),
}

/// Mean and sample variance of the per-record squared distance from the centroid,
/// scaled by n / (n - 1) so that the mean is the total variance.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SpreadMoments {
    pub mean: f64,
    pub variance: f64,
}

/// One principal direction of the baseline covariance.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Component {
    /// Ritz value: variance along `direction`.
    pub value: f64,
    /// Lanczos residual bound on `value`.
    pub residual: f64,
    /// Unit vector, sign fixed so its largest-magnitude entry is positive.
    pub direction: Vec<f64>,
}

/// Content-free summary of baseline embeddings.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct EmbeddingProfile {
    pub version: u32,
    pub n: usize,
    pub dim: usize,
    pub centroid: Vec<f64>,
    pub spread: SpreadMoments,
    /// Total variance (trace of the sample covariance).
    pub trace: f64,
    pub components: Vec<Component>,
    /// Mean variance per dimension outside the components.
    pub tail_variance: f64,
}

/// Thresholds for [`check`].
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct EmbeddingThresholds {
    pub min_n: usize,
    pub alpha: f64,
    /// Relative change in total variance needed besides `alpha`.
    pub spread_change: f64,
    /// Shift ratio needed besides `alpha`.
    pub shift_ratio: f64,
    /// Window records listed as most aligned with the shift.
    pub top: usize,
}

impl Default for EmbeddingThresholds {
    fn default() -> Self {
        Self {
            min_n: 30,
            alpha: 0.01,
            spread_change: 0.25,
            shift_ratio: 1.5,
            top: 5,
        }
    }
}

/// Result of the spread signal.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SpreadResult {
    pub state: String,
    pub baseline_trace: f64,
    pub window_trace: f64,
    pub ratio: f64,
    pub z: f64,
    pub p_value: f64,
}

/// A window record and its whitened projection on the shift direction.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Aligned {
    pub index: usize,
    pub score: f64,
}

/// Result of the shift signal.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ShiftResult {
    pub state: String,
    /// Weighted shift over its expectation with no change (about 1).
    pub ratio: f64,
    pub threshold: f64,
    pub statistic: f64,
    pub scale: f64,
    pub df: f64,
    pub p_value: f64,
    /// Share of the weighted shift outside the baseline's components.
    pub rare_share: f64,
    pub aligned: Vec<Aligned>,
}

/// Both signals for one window.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct EmbeddingCheck {
    pub n_baseline: usize,
    pub n_window: usize,
    pub spread: SpreadResult,
    pub shift: ShiftResult,
}

/// One window of [`validity`].
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WindowVerdict {
    pub start: usize,
    pub end: usize,
    pub spread: String,
    pub shift: String,
}

// -- deterministic numbers -----------------------------------------------------

struct XorShift32(u32);

impl XorShift32 {
    fn next(&mut self) -> u32 {
        let mut x = self.0;
        x ^= x << 13;
        x ^= x >> 17;
        x ^= x << 5;
        self.0 = x;
        x
    }

    /// Uniform in [-0.5, 0.5).
    fn centered(&mut self) -> f64 {
        self.next() as f64 / 4_294_967_296.0 - 0.5
    }
}

fn dot(a: &[f64], b: &[f64]) -> f64 {
    let mut s = 0.0;
    for i in 0..a.len() {
        s += a[i] * b[i];
    }
    s
}

fn norm(a: &[f64]) -> f64 {
    dot(a, a).sqrt()
}

/// Regularized upper incomplete gamma Q(a, x).
fn gammaincc(a: f64, x: f64) -> f64 {
    if x <= 0.0 {
        return 1.0;
    }
    if x.is_infinite() {
        return 0.0;
    }
    let log_prefix = -x + a * x.ln() - ln_gamma(a);
    if x < a + 1.0 {
        let mut ap = a;
        let mut term = 1.0 / a;
        let mut total = term;
        for _ in 0..1000 {
            ap += 1.0;
            term *= x / ap;
            total += term;
            if term.abs() < total.abs() * 1e-15 {
                break;
            }
        }
        return (1.0 - total * log_prefix.exp()).max(0.0);
    }
    let tiny = 1e-300;
    let mut b = x + 1.0 - a;
    let mut c = 1.0 / tiny;
    let mut d = 1.0 / b;
    let mut h = d;
    for i in 1..1000 {
        let an = -(i as f64) * (i as f64 - a);
        b += 2.0;
        d = an * d + b;
        if d.abs() < tiny {
            d = tiny;
        }
        c = b + an / c;
        if c.abs() < tiny {
            c = tiny;
        }
        d = 1.0 / d;
        let delta = d * c;
        h *= delta;
        if (delta - 1.0).abs() < 1e-15 {
            break;
        }
    }
    (log_prefix.exp() * h).min(1.0)
}

/// ln Gamma(x) for x > 0 (Lanczos, g = 7, 9 terms).
fn ln_gamma(x: f64) -> f64 {
    const G: [f64; 9] = [
        0.999_999_999_999_809_9,
        676.520_368_121_885_1,
        -1_259.139_216_722_402_8,
        771.323_428_777_653_1,
        -176.615_029_162_140_6,
        12.507_343_278_686_905,
        -0.138_571_095_265_720_12,
        9.984_369_578_019_572e-6,
        1.505_632_735_149_311_6e-7,
    ];
    if x < 0.5 {
        let pi = std::f64::consts::PI;
        return (pi / (pi * x).sin()).ln() - ln_gamma(1.0 - x);
    }
    let x = x - 1.0;
    let mut a = G[0];
    let t = x + 7.5;
    for (i, g) in G.iter().enumerate().skip(1) {
        a += g / (x + i as f64);
    }
    0.5 * (2.0 * std::f64::consts::PI).ln() + (x + 0.5) * t.ln() - t + a.ln()
}

fn chi2_sf(stat: f64, df: f64) -> f64 {
    gammaincc(df / 2.0, stat / 2.0)
}

fn normal_two_sided(z: f64) -> f64 {
    gammaincc(0.5, z * z / 2.0)
}

// -- linear algebra --------------------------------------------------------------

fn validate(vectors: &[Vec<f64>]) -> Result<usize, EmbeddingDriftError> {
    let dim = vectors.first().map(|v| v.len()).unwrap_or(0);
    if vectors.is_empty() {
        return Err(EmbeddingDriftError::TooFew(0));
    }
    if dim == 0 {
        return Err(EmbeddingDriftError::EmptyVector);
    }
    for (index, v) in vectors.iter().enumerate() {
        if v.len() != dim {
            return Err(EmbeddingDriftError::Ragged {
                index,
                got: v.len(),
                expected: dim,
            });
        }
        if v.iter().any(|x| !x.is_finite()) {
            return Err(EmbeddingDriftError::NotFinite(index));
        }
    }
    let largest = vectors
        .iter()
        .flat_map(|v| v.iter())
        .fold(0.0_f64, |m, x| m.max(x.abs()));
    if largest != 0.0 && !(VALUE_RANGE.0..=VALUE_RANGE.1).contains(&largest) {
        return Err(EmbeddingDriftError::OutOfRange(largest));
    }
    Ok(dim)
}

/// Column means by compensated (Neumaier) summation, so the rounding error does
/// not grow with the number of rows or depend on their order.
fn mean(vectors: &[&Vec<f64>], dim: usize) -> Vec<f64> {
    let mut sum = vec![0.0; dim];
    let mut carry = vec![0.0; dim];
    for v in vectors {
        for i in 0..dim {
            let t = sum[i] + v[i];
            carry[i] += if sum[i].abs() >= v[i].abs() {
                (sum[i] - t) + v[i]
            } else {
                (v[i] - t) + sum[i]
            };
            sum[i] = t;
        }
    }
    let n = vectors.len() as f64;
    sum.iter().zip(&carry).map(|(s, c)| (s + c) / n).collect()
}

/// Squared distances scaled by n / (n - 1), so their mean is the total variance
/// whatever the sample size.
fn unbiased(distances: &[f64]) -> Vec<f64> {
    let n = distances.len();
    let scale = if n > 1 {
        n as f64 / (n - 1) as f64
    } else {
        1.0
    };
    distances.iter().map(|d| d * scale).collect()
}

/// sqrt(a^2 + b^2) without under- or overflow, written out so the TypeScript port
/// computes the same bits.
fn hypot(a: f64, b: f64) -> f64 {
    let (x, y) = (a.abs(), b.abs());
    let (big, small) = if x >= y { (x, y) } else { (y, x) };
    if big == 0.0 || big.is_infinite() {
        return big;
    }
    let r = small / big;
    big * (1.0 + r * r).sqrt()
}

/// Sum by compensated (Neumaier) summation.
fn sum_compensated(values: impl Iterator<Item = f64>) -> f64 {
    let (mut sum, mut carry) = (0.0_f64, 0.0_f64);
    for x in values {
        let t = sum + x;
        carry += if sum.abs() >= x.abs() {
            (sum - t) + x
        } else {
            (x - t) + sum
        };
        sum = t;
    }
    sum + carry
}

fn moments(values: &[f64]) -> SpreadMoments {
    let n = values.len() as f64;
    let m = sum_compensated(values.iter().copied()) / n;
    let s = sum_compensated(values.iter().map(|v| (v - m) * (v - m)));
    SpreadMoments {
        mean: m,
        variance: if values.len() > 1 { s / (n - 1.0) } else { 0.0 },
    }
}

/// Centered rows and the sample covariance as a matrix-vector product.
struct Centered {
    rows: Vec<Vec<f64>>,
    dim: usize,
}

impl Centered {
    fn new(vectors: &[&Vec<f64>], centroid: &[f64]) -> Self {
        let rows = vectors
            .iter()
            .map(|v| v.iter().zip(centroid).map(|(x, c)| x - c).collect())
            .collect();
        Self {
            rows,
            dim: centroid.len(),
        }
    }

    fn covariance_times(&self, v: &[f64]) -> Vec<f64> {
        let mut out = vec![0.0; self.dim];
        for row in &self.rows {
            let y = dot(row, v);
            for i in 0..self.dim {
                out[i] += row[i] * y;
            }
        }
        let scale = (self.rows.len() - 1) as f64;
        for x in out.iter_mut() {
            *x /= scale;
        }
        out
    }
}

/// Eigenvalues and eigenvectors of a symmetric tridiagonal matrix (EISPACK tql2,
/// as in JAMA). `diag` has n entries, `off` n - 1. Returns values ascending and
/// the eigenvectors as columns of an n x n matrix.
fn tridiagonal_eigen(diag: &[f64], off: &[f64]) -> (Vec<f64>, Vec<Vec<f64>>) {
    let n = diag.len();
    let mut d = diag.to_vec();
    let mut e = vec![0.0; n];
    e[..n.saturating_sub(1)].copy_from_slice(off);
    let mut v: Vec<Vec<f64>> = (0..n)
        .map(|i| (0..n).map(|j| if i == j { 1.0 } else { 0.0 }).collect())
        .collect();
    let mut f = 0.0;
    let mut tst1: f64 = 0.0;
    let eps = f64::EPSILON;
    for l in 0..n {
        tst1 = tst1.max(d[l].abs() + e[l].abs());
        let mut m = l;
        while m < n {
            if e[m].abs() <= eps * tst1 {
                break;
            }
            m += 1;
        }
        if m > l {
            loop {
                let g = d[l];
                let mut p = (d[l + 1] - g) / (2.0 * e[l]);
                let mut r = hypot(p, 1.0);
                if p < 0.0 {
                    r = -r;
                }
                d[l] = e[l] / (p + r);
                d[l + 1] = e[l] * (p + r);
                let dl1 = d[l + 1];
                let h = g - d[l];
                for item in d.iter_mut().skip(l + 2) {
                    *item -= h;
                }
                f += h;
                p = d[m];
                let mut c = 1.0;
                let mut c2 = c;
                let mut c3 = c;
                let el1 = e[l + 1];
                let mut s = 0.0;
                let mut s2 = 0.0;
                let mut i = m;
                while i > l {
                    i -= 1;
                    c3 = c2;
                    c2 = c;
                    s2 = s;
                    let g = c * e[i];
                    let h = c * p;
                    r = hypot(p, e[i]);
                    e[i + 1] = s * r;
                    s = e[i] / r;
                    c = p / r;
                    p = c * d[i] - s * g;
                    d[i + 1] = h + s * (c * g + s * d[i]);
                    for row in v.iter_mut() {
                        let h = row[i + 1];
                        row[i + 1] = s * row[i] + c * h;
                        row[i] = c * row[i] - s * h;
                    }
                }
                p = -s * s2 * c3 * el1 * e[l] / dl1;
                e[l] = s * p;
                d[l] = c * p;
                if e[l].abs() <= eps * tst1 {
                    break;
                }
            }
        }
        d[l] += f;
        e[l] = 0.0;
    }
    // Selection sort ascending, moving eigenvector columns with their values.
    for i in 0..n.saturating_sub(1) {
        let mut k = i;
        for j in i + 1..n {
            if d[j] < d[k] {
                k = j;
            }
        }
        if k != i {
            d.swap(i, k);
            for row in v.iter_mut() {
                row.swap(i, k);
            }
        }
    }
    (d, v)
}

/// Two passes of Gram-Schmidt against an orthonormal `basis`.
fn orthogonalize(z: &mut [f64], basis: &[Vec<f64>]) {
    for _ in 0..2 {
        for b in basis {
            let c = dot(b, z);
            for i in 0..z.len() {
                z[i] -= c * b[i];
            }
        }
    }
}

/// The power of two that brings `largest` to [1, 2); 1 for zero.
fn pow2_scale(largest: f64) -> f64 {
    if largest == 0.0 || !largest.is_finite() {
        return 1.0;
    }
    let exponent = (((largest.to_bits() >> 52) & 0x7ff) as i64 - 1023).clamp(-1022, 1022);
    f64::from_bits(((1023 - exponent) as u64) << 52)
}

/// Top `k` covariance eigenpairs by Lanczos with full reorthogonalization, on
/// the rows scaled by a power of two (exact) so that no product under- or
/// overflows; values and residuals are scaled back.
fn principal(data: &Centered, k: usize, trace: f64) -> Vec<Component> {
    let largest = data
        .rows
        .iter()
        .flat_map(|r| r.iter())
        .fold(0.0_f64, |m, x| m.max(x.abs()));
    let s = pow2_scale(largest);
    let scaled = Centered {
        rows: data
            .rows
            .iter()
            .map(|r| r.iter().map(|x| x * s).collect())
            .collect(),
        dim: data.dim,
    };
    let inv = 1.0 / s;
    principal_scaled(&scaled, k, trace * s * s)
        .into_iter()
        .map(|c| Component {
            value: c.value * inv * inv,
            residual: c.residual * inv * inv,
            direction: c.direction,
        })
        .collect()
}

fn principal_scaled(data: &Centered, k: usize, trace: f64) -> Vec<Component> {
    let dim = data.dim;
    // Restarts let the run go past the data's rank.
    let steps = dim.min((3 * k).max(k + 20));
    if steps == 0 || k == 0 || trace <= 0.0 {
        return Vec::new();
    }
    let mut rng = XorShift32(SEED_START);
    let mut q: Vec<f64> = (0..dim).map(|_| rng.centered()).collect();
    let q_norm = norm(&q);
    for x in q.iter_mut() {
        *x /= q_norm;
    }
    let mut basis: Vec<Vec<f64>> = vec![q];
    let mut alphas: Vec<f64> = Vec::new();
    let mut betas: Vec<f64> = Vec::new();
    for j in 0..steps {
        let mut z = data.covariance_times(&basis[j]);
        alphas.push(dot(&basis[j], &z));
        orthogonalize(&mut z, &basis);
        let beta = norm(&z);
        if j + 1 == steps {
            break;
        }
        if beta > 1e-12 * trace {
            betas.push(beta);
            for x in z.iter_mut() {
                *x /= beta;
            }
            basis.push(z);
            continue;
        }
        // Invariant subspace found: restart from a fresh vector orthogonal to the
        // basis, so repeated eigenvalues get one direction each.
        let mut fresh: Vec<f64> = (0..dim).map(|_| rng.centered()).collect();
        orthogonalize(&mut fresh, &basis);
        let len = norm(&fresh);
        if len <= 1e-8 {
            break;
        }
        betas.push(0.0);
        for x in fresh.iter_mut() {
            *x /= len;
        }
        basis.push(fresh);
    }
    let m = alphas.len();
    let (values, vectors) = tridiagonal_eigen(&alphas, &betas[..m - 1]);
    let mut out = Vec::new();
    for idx in (0..m).rev().take(k) {
        let mut direction = vec![0.0; dim];
        for (row, b) in basis.iter().enumerate() {
            let w = vectors[row][idx];
            for i in 0..dim {
                direction[i] += w * b[i];
            }
        }
        let len = norm(&direction);
        for x in direction.iter_mut() {
            *x /= len;
        }
        let mut big = 0;
        for i in 1..dim {
            if direction[i].abs() > direction[big].abs() {
                big = i;
            }
        }
        if direction[big] < 0.0 {
            for x in direction.iter_mut() {
                *x = -*x;
            }
        }
        let value = values[idx].max(0.0);
        let cv = data.covariance_times(&direction);
        let residual = cv
            .iter()
            .zip(&direction)
            .map(|(a, d)| (a - value * d) * (a - value * d))
            .sum::<f64>()
            .sqrt();
        out.push(Component {
            value,
            residual,
            direction,
        });
    }
    out
}

/// A vector's projections on the components and its residual outside them.
/// Modified Gram-Schmidt, run twice.
fn split(profile: &EmbeddingProfile, x: &[f64]) -> (Vec<f64>, Vec<f64>) {
    let mut proj = vec![0.0; profile.components.len()];
    let mut rest = x.to_vec();
    for _ in 0..2 {
        for (p, c) in proj.iter_mut().zip(&profile.components) {
            let q = dot(&c.direction, &rest);
            *p += q;
            for (r, d) in rest.iter_mut().zip(&c.direction) {
                *r -= q * d;
            }
        }
    }
    (proj, rest)
}

/// Weighted squared shift `s' W s` and the share of it outside the components.
fn weighted_shift(profile: &EmbeddingProfile, shift: &[f64]) -> (f64, f64) {
    let floor = tail_floor(profile);
    let (proj, rest) = split(profile, shift);
    let mut principal_part = 0.0;
    for (c, p) in profile.components.iter().zip(&proj) {
        principal_part += p * p / c.value.max(floor);
    }
    let tail_part = if profile.dim > profile.components.len() {
        dot(&rest, &rest) / floor
    } else {
        0.0
    };
    let total = principal_part + tail_part;
    (total, if total > 0.0 { tail_part / total } else { 0.0 })
}

fn fmix32(mut h: u32) -> u32 {
    h ^= h >> 16;
    h = h.wrapping_mul(0x85EB_CA6B);
    h ^= h >> 13;
    h = h.wrapping_mul(0xC2B2_AE35);
    h ^ (h >> 16)
}

fn row_hash(v: &[f64]) -> u32 {
    let mut h: u32 = 0x811C_9DC5;
    for x in v {
        let bits = x.to_bits();
        for word in [bits as u32, (bits >> 32) as u32] {
            h = fmix32(h ^ word);
        }
    }
    h
}

/// Total order on rows by the bit patterns of their values.
fn cmp_rows(a: &[f64], b: &[f64]) -> std::cmp::Ordering {
    for (x, y) in a.iter().zip(b) {
        let o = x.to_bits().cmp(&y.to_bits());
        if o != std::cmp::Ordering::Equal {
            return o;
        }
    }
    std::cmp::Ordering::Equal
}

/// Indices of MOMENT_SAMPLE rows chosen by a hash of their values and of how
/// many identical rows came before (so repeated outputs are sampled at their
/// frequency). The choice does not depend on the order of the rows.
fn sample_by_content(raw: &[Vec<f64>]) -> Vec<usize> {
    let hashes: Vec<u32> = raw.iter().map(|v| row_hash(v)).collect();
    let mut order: Vec<usize> = (0..raw.len()).collect();
    order.sort_by(|&a, &b| {
        hashes[a]
            .cmp(&hashes[b])
            .then_with(|| cmp_rows(&raw[a], &raw[b]))
    });
    let mut keyed: Vec<(u32, usize)> = Vec::with_capacity(order.len());
    let mut occurrence: u32 = 0;
    for (pos, &i) in order.iter().enumerate() {
        if pos > 0 {
            let j = order[pos - 1];
            let same = hashes[i] == hashes[j] && cmp_rows(&raw[i], &raw[j]).is_eq();
            occurrence = if same { occurrence + 1 } else { 0 };
        }
        keyed.push((
            fmix32(hashes[i] ^ fmix32(occurrence.wrapping_add(SEED_START))),
            i,
        ));
    }
    keyed.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| cmp_rows(&raw[a.1], &raw[b.1])));
    keyed.truncate(MOMENT_SAMPLE);
    keyed.into_iter().map(|(_, i)| i).collect()
}

/// Whether a total variance is only rounding noise around `centroid`.
fn negligible(trace: f64, centroid: &[f64]) -> bool {
    (4.0 * f64::EPSILON).powi(2) * dot(centroid, centroid) >= trace
}

fn tail_floor(profile: &EmbeddingProfile) -> f64 {
    profile
        .tail_variance
        .max(1e-8 * profile.trace / profile.dim as f64)
        .max(f64::MIN_POSITIVE)
}

/// Summarize baseline `vectors` keeping `components` principal directions.
pub fn build_profile(
    vectors: &[Vec<f64>],
    components: usize,
) -> Result<EmbeddingProfile, EmbeddingDriftError> {
    let dim = validate(vectors)?;
    if vectors.len() < 3 {
        return Err(EmbeddingDriftError::TooFew(vectors.len()));
    }
    let all: Vec<&Vec<f64>> = vectors.iter().collect();
    let centroid = mean(&all, dim);
    let data = Centered::new(&all, &centroid);
    let distances: Vec<f64> = data.rows.iter().map(|r| dot(r, r)).collect();
    let spread = moments(&unbiased(&distances));
    let mut trace = 0.0;
    for d in &distances {
        trace += d;
    }
    trace /= (vectors.len() - 1) as f64;
    let comps = principal(&data, components.min(dim), trace);
    let mut kept = 0.0;
    for c in &comps {
        kept += c.value;
    }
    let tail_dims = dim - comps.len();
    let tail_trace = (trace - kept).max(0.0);
    let tail_variance = if tail_dims > 0 {
        tail_trace / tail_dims as f64
    } else {
        0.0
    };
    Ok(EmbeddingProfile {
        version: PROFILE_VERSION,
        n: vectors.len(),
        dim,
        centroid,
        spread,
        trace,
        components: comps,
        tail_variance,
    })
}

/// `a' W b` for the profile's weight matrix W, given each vector's projections
/// on the components and its residual outside them (from `split`).
fn weighted_inner(
    profile: &EmbeddingProfile,
    floor: f64,
    pa: &[f64],
    ra: &[f64],
    pb: &[f64],
    rb: &[f64],
) -> f64 {
    let mut principal_part = 0.0;
    for (c, (x, y)) in profile.components.iter().zip(pa.iter().zip(pb)) {
        principal_part += x * y / c.value.max(floor);
    }
    if profile.components.len() >= profile.dim {
        return principal_part;
    }
    principal_part + dot(ra, rb) / floor
}

/// tr(W C_b) and tr((W C_b)^2) from the profile itself (in-sample).
fn baseline_moments(profile: &EmbeddingProfile, floor: f64) -> (f64, f64) {
    let (mut first, mut second) = (0.0, 0.0);
    for c in &profile.components {
        let r = c.value / c.value.max(floor);
        first += r;
        second += r * r;
    }
    let tail_dims = profile.dim.saturating_sub(profile.components.len()) as f64;
    let r = profile.tail_variance / floor;
    (first + tail_dims * r, second + tail_dims * r * r)
}

/// Estimates of tr(W C) and tr((W C)^2) from the window's own covariance.
fn window_moments(profile: &EmbeddingProfile, data: &Centered, raw: &[Vec<f64>]) -> (f64, f64) {
    let floor = tail_floor(profile);
    let all = data.rows.len();
    let dim = profile.dim;
    let tail = profile.components.len() < dim;
    // tr((W S)^2) = sum_ij (x_i' W x_j)^2 / (m - 1)^2. Exact over every row when
    // that costs no more than the sampled form: by the m x m Gram matrix for a
    // small window, else by the d x d matrix sum_i y_i y_i' with y_i = W^(1/2) x_i.
    // Beyond that, MOMENT_SAMPLE rows chosen by content (sample_by_content).
    let (m, first, sum_sq) = if all <= MOMENT_SAMPLE || all * dim > MOMENT_SAMPLE * MOMENT_SAMPLE {
        let picked: Vec<usize> = if all <= MOMENT_SAMPLE {
            (0..all).collect()
        } else {
            sample_by_content(raw)
        };
        let parts: Vec<(Vec<f64>, Vec<f64>)> = picked
            .iter()
            .map(|&i| split(profile, &data.rows[i]))
            .collect();
        let mut first = 0.0;
        for (p, r) in &parts {
            first += weighted_inner(profile, floor, p, r, p, r);
        }
        let mut sum_sq = 0.0;
        for (pi, ri) in &parts {
            for (pj, rj) in &parts {
                let g = weighted_inner(profile, floor, pi, ri, pj, rj);
                sum_sq += g * g;
            }
        }
        (parts.len(), first, sum_sq)
    } else {
        let root_floor = floor.sqrt();
        let mut gram = vec![0.0; dim * dim];
        for row in &data.rows {
            let (p, r) = split(profile, row);
            let mut y: Vec<f64> = if tail {
                r.iter().map(|x| x / root_floor).collect()
            } else {
                vec![0.0; dim]
            };
            for (c, pc) in profile.components.iter().zip(&p) {
                let coef = pc / c.value.max(floor).sqrt();
                for (yi, d) in y.iter_mut().zip(&c.direction) {
                    *yi += coef * d;
                }
            }
            for i in 0..dim {
                for j in 0..dim {
                    gram[i * dim + j] += y[i] * y[j];
                }
            }
        }
        let first: f64 = (0..dim).map(|i| gram[i * dim + i]).sum();
        let sum_sq: f64 = gram.iter().map(|g| g * g).sum();
        (all, first, sum_sq)
    };
    let full_first = if m == all {
        first
    } else {
        let mut f = 0.0;
        for row in &data.rows {
            let (p, r) = split(profile, row);
            f += weighted_inner(profile, floor, &p, &r, &p, &r);
        }
        f
    };
    let trace_wc = full_first / (all - 1) as f64;
    // Bai-Saranadasa correction for the bias of a squared sample covariance.
    let mf = m as f64;
    let raw = sum_sq / ((mf - 1.0) * (mf - 1.0));
    let trace_used = first / (mf - 1.0);
    let second = if m > 2 {
        (mf - 1.0) * (mf - 1.0) / ((mf - 2.0) * (mf + 1.0))
            * (raw - trace_used * trace_used / (mf - 1.0))
    } else {
        raw
    };
    (trace_wc, second.max(trace_wc * trace_wc / dim as f64))
}

fn validate_profile(profile: &EmbeddingProfile) -> Result<(), EmbeddingDriftError> {
    let bad = |why: String| Err(EmbeddingDriftError::InvalidProfile(why));
    if profile.dim == 0 || profile.centroid.len() != profile.dim {
        return bad(format!(
            "centroid has {} entries for dim {}",
            profile.centroid.len(),
            profile.dim
        ));
    }
    if profile.n < 3 {
        return bad(format!("n is {}", profile.n));
    }
    if profile.components.len() > profile.dim {
        return bad(format!(
            "{} components for dim {}",
            profile.components.len(),
            profile.dim
        ));
    }
    for (i, c) in profile.components.iter().enumerate() {
        if c.direction.len() != profile.dim {
            return bad(format!(
                "component {i} has {} entries for dim {}",
                c.direction.len(),
                profile.dim
            ));
        }
    }
    let scalars = [
        profile.trace,
        profile.tail_variance,
        profile.spread.mean,
        profile.spread.variance,
    ];
    let finite = scalars.iter().all(|x| x.is_finite())
        && profile.centroid.iter().all(|x| x.is_finite())
        && profile
            .components
            .iter()
            .all(|c| c.value.is_finite() && c.direction.iter().all(|x| x.is_finite()));
    if !finite {
        return bad("a value is not finite".into());
    }
    Ok(())
}

/// Compare window `vectors` with `profile`.
fn validate_thresholds(t: &EmbeddingThresholds) -> Result<(), EmbeddingDriftError> {
    let bad = |why: String| Err(EmbeddingDriftError::InvalidThreshold(why));
    if !(t.alpha > 0.0 && t.alpha < 1.0) {
        return bad(format!("alpha must be between 0 and 1, got {}", t.alpha));
    }
    if !t.spread_change.is_finite() || t.spread_change < 0.0 {
        return bad(format!(
            "spread_change must be finite and at least 0, got {}",
            t.spread_change
        ));
    }
    if !t.shift_ratio.is_finite() || t.shift_ratio < 0.0 {
        return bad(format!(
            "shift_ratio must be finite and at least 0, got {}",
            t.shift_ratio
        ));
    }
    Ok(())
}

pub fn check(
    profile: &EmbeddingProfile,
    vectors: &[Vec<f64>],
    thresholds: &EmbeddingThresholds,
) -> Result<EmbeddingCheck, EmbeddingDriftError> {
    if profile.version != PROFILE_VERSION {
        return Err(EmbeddingDriftError::Version(profile.version));
    }
    validate_profile(profile)?;
    validate_thresholds(thresholds)?;
    let dim = validate(vectors)?;
    if dim != profile.dim {
        return Err(EmbeddingDriftError::Ragged {
            index: 0,
            got: dim,
            expected: profile.dim,
        });
    }
    let nb = profile.n;
    let nw = vectors.len();
    // A baseline whose variance is only rounding noise gives neither signal a scale.
    let degenerate = negligible(profile.trace, &profile.centroid);
    let enough = nb >= thresholds.min_n && nw >= thresholds.min_n && nw >= 2 && !degenerate;
    let all: Vec<&Vec<f64>> = vectors.iter().collect();
    let centroid = mean(&all, dim);
    let data = Centered::new(&all, &centroid);
    let distances: Vec<f64> = data.rows.iter().map(|r| dot(r, r)).collect();
    let spread = moments(&unbiased(&distances));
    let window_trace = if nw > 1 {
        let mut t = 0.0;
        for d in &distances {
            t += d;
        }
        t / (nw - 1) as f64
    } else {
        0.0
    };
    let ratio = if degenerate {
        0.0
    } else {
        window_trace / profile.trace
    };
    // Floored so that constant squared distances on both sides still test a difference.
    let se = (profile.spread.variance / nb as f64 + spread.variance / nw as f64)
        .sqrt()
        .max(1e-12 * profile.spread.mean.abs().max(spread.mean.abs()));
    let diff = spread.mean - profile.spread.mean;
    let z = if se > 0.0 {
        diff / se
    } else if diff != 0.0 {
        diff.signum() * f64::MAX
    } else {
        0.0
    };
    let spread_p = normal_two_sided(z);
    let spread_state = if !enough {
        "insufficient_data"
    } else if spread_p < thresholds.alpha && (ratio - 1.0).abs() > thresholds.spread_change {
        "attention"
    } else {
        "ok"
    };
    let spread_result = SpreadResult {
        state: spread_state.into(),
        baseline_trace: profile.trace,
        window_trace,
        ratio,
        z,
        p_value: spread_p,
    };
    if degenerate {
        return Ok(EmbeddingCheck {
            n_baseline: nb,
            n_window: nw,
            spread: spread_result,
            shift: ShiftResult {
                state: "insufficient_data".into(),
                ratio: 0.0,
                threshold: thresholds.shift_ratio,
                statistic: 0.0,
                scale: 0.0,
                df: 0.0,
                p_value: 1.0,
                rare_share: 0.0,
                aligned: Vec::new(),
            },
        });
    }

    let shift: Vec<f64> = centroid
        .iter()
        .zip(&profile.centroid)
        .map(|(w, b)| w - b)
        .collect();
    let (weighted, rare_share) = weighted_shift(profile, &shift);
    let statistic = weighted;
    let floor = tail_floor(profile);
    let (window_w, window_w2) = window_moments(profile, &data, vectors);
    // Moments of s'Ws with no change: s has covariance C_b / nb + C_w / nw. C_w
    // comes from the window; C_b is taken as C_w scaled by the trace ratio. With
    // no window variance, C_b's own in-sample moments stand in.
    let (sum_w, sum_w2) = if window_w > 0.0 && !negligible(window_trace, &centroid) {
        let f = profile.trace / window_trace / nb as f64 + 1.0 / nw as f64;
        (window_w * f, window_w2 * f * f)
    } else {
        let (b1, b2) = baseline_moments(profile, floor);
        (b1 / nb as f64, b2 / (nb as f64 * nb as f64))
    };
    let usable = sum_w > 0.0 && sum_w2 > 0.0 && sum_w.is_finite() && sum_w2.is_finite();
    let (scale, df, p_value, shift_ratio) = if usable {
        let scale = sum_w2 / sum_w;
        let df = sum_w * sum_w / sum_w2;
        (scale, df, chi2_sf(statistic / scale, df), statistic / sum_w)
    } else {
        (0.0, 0.0, 1.0, 0.0)
    };
    let threshold = thresholds.shift_ratio;
    let shift_state = if !enough || !usable {
        "insufficient_data"
    } else if p_value < thresholds.alpha && shift_ratio > threshold {
        "attention"
    } else {
        "ok"
    };

    // Whitened shift direction w = W s; score = (x - mu_b) . w / sqrt(s . w).
    let (shift_proj, rest) = split(profile, &shift);
    let tail_weight = if profile.components.len() >= dim {
        0.0
    } else {
        1.0 / floor
    };
    let mut w: Vec<f64> = rest.iter().map(|r| r * tail_weight).collect();
    for (c, p) in profile.components.iter().zip(&shift_proj) {
        let coef = p / c.value.max(floor);
        for (x, d) in w.iter_mut().zip(&c.direction) {
            *x += coef * d;
        }
    }
    let unit = dot(&shift, &w).sqrt();
    let mut aligned: Vec<Aligned> = Vec::new();
    if unit > 0.0 && thresholds.top > 0 {
        for (index, v) in vectors.iter().enumerate() {
            let mut s = 0.0;
            for i in 0..dim {
                s += (v[i] - profile.centroid[i]) * w[i];
            }
            aligned.push(Aligned {
                index,
                score: s / unit,
            });
        }
        aligned.sort_by(|a, b| {
            b.score
                .partial_cmp(&a.score)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then(a.index.cmp(&b.index))
        });
        aligned.truncate(thresholds.top);
    }
    Ok(EmbeddingCheck {
        n_baseline: nb,
        n_window: nw,
        spread: spread_result,
        shift: ShiftResult {
            state: shift_state.into(),
            ratio: shift_ratio,
            threshold,
            statistic,
            scale,
            df,
            p_value,
            rare_share,
            aligned,
        },
    })
}

/// Build a profile from the first `baseline_n` vectors, then check consecutive
/// windows of `window_n` after it until the vectors run out.
pub fn validity(
    vectors: &[Vec<f64>],
    baseline_n: usize,
    window_n: usize,
    components: usize,
    thresholds: &EmbeddingThresholds,
) -> Result<Vec<WindowVerdict>, EmbeddingDriftError> {
    if baseline_n > vectors.len() {
        return Err(EmbeddingDriftError::TooFew(vectors.len()));
    }
    validate_thresholds(thresholds)?;
    let profile = build_profile(&vectors[..baseline_n], components)?;
    let mut out = Vec::new();
    let mut start = baseline_n;
    if window_n == 0 {
        return Err(EmbeddingDriftError::EmptyWindow);
    }
    while let Some(end) = start
        .checked_add(window_n)
        .filter(|&end| end <= vectors.len())
    {
        let result = check(&profile, &vectors[start..end], thresholds)?;
        out.push(WindowVerdict {
            start,
            end,
            spread: result.spread.state,
            shift: result.shift.state,
        });
        start += window_n;
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn gaussian(rng: &mut XorShift32) -> f64 {
        // Irwin-Hall approximation: sum of 12 uniforms minus 6, variance 1.
        let mut s = 0.0;
        for _ in 0..12 {
            s += rng.centered();
        }
        s
    }

    /// Power-law spectrum: dimension i has standard deviation (i + 1)^-0.6.
    fn sample(n: usize, dim: usize, seed: u32) -> Vec<Vec<f64>> {
        let mut rng = XorShift32(seed);
        (0..n)
            .map(|_| {
                (0..dim)
                    .map(|i| gaussian(&mut rng) * ((i + 1) as f64).powf(-0.6))
                    .collect()
            })
            .collect()
    }

    #[test]
    fn tridiagonal_eigen_reconstructs_the_matrix() {
        let diag = [4.0, 1.0, 3.0, 2.0, 5.0];
        let off = [1.0, -2.0, 0.5, 0.25];
        let (values, vectors) = tridiagonal_eigen(&diag, &off);
        for k in 0..5 {
            let x: Vec<f64> = (0..5).map(|i| vectors[i][k]).collect();
            for i in 0..5 {
                let mut tx = diag[i] * x[i];
                if i > 0 {
                    tx += off[i - 1] * x[i - 1];
                }
                if i < 4 {
                    tx += off[i] * x[i + 1];
                }
                assert!((tx - values[k] * x[i]).abs() < 1e-12, "column {k} row {i}");
            }
        }
        assert!(values.windows(2).all(|w| w[0] <= w[1]));
    }

    #[test]
    fn principal_values_match_the_planted_spectrum() {
        let vectors = sample(4000, 24, 7);
        let profile = build_profile(&vectors, 4).unwrap();
        for (i, c) in profile.components.iter().enumerate() {
            let want = ((i + 1) as f64).powf(-1.2);
            assert!(
                (c.value / want - 1.0).abs() < 0.1,
                "component {i}: {} vs {want}",
                c.value
            );
            assert!(c.direction[i].abs() > 0.95, "component {i} direction");
        }
    }

    #[test]
    fn no_change_rarely_flags_and_a_planted_change_does() {
        let t = EmbeddingThresholds::default();
        let mut false_alarms = 0;
        for seed in 1..41u32 {
            let base = build_profile(&sample(300, 32, seed), 8).unwrap();
            let same = check(&base, &sample(200, 32, seed + 1000), &t).unwrap();
            if same.shift.state == "attention" || same.spread.state == "attention" {
                false_alarms += 1;
            }
        }
        assert!(false_alarms <= 2, "{false_alarms} false alarms in 40");

        let base = build_profile(&sample(300, 32, 1), 8).unwrap();
        let mut narrowed = sample(200, 32, 99);
        for v in narrowed.iter_mut() {
            for x in v.iter_mut() {
                *x *= 0.5;
            }
        }
        let r = check(&base, &narrowed, &t).unwrap();
        assert_eq!(r.spread.state, "attention");
        assert!((r.spread.ratio - 0.25).abs() < 0.05);
    }

    #[test]
    fn a_shift_in_a_rare_direction_outweighs_the_same_shift_in_a_common_one() {
        let t = EmbeddingThresholds::default();
        let base = build_profile(&sample(400, 32, 3), 8).unwrap();
        let mut common = sample(200, 32, 4);
        let mut rare = sample(200, 32, 4);
        for v in common.iter_mut() {
            v[0] += 0.15;
        }
        for v in rare.iter_mut() {
            v[31] += 0.15;
        }
        let c = check(&base, &common, &t).unwrap();
        let r = check(&base, &rare, &t).unwrap();
        assert_eq!(c.shift.state, "ok");
        assert_eq!(r.shift.state, "attention");
        assert!(r.shift.rare_share > 0.9);
    }

    #[test]
    fn aligned_records_are_the_shifted_ones() {
        let t = EmbeddingThresholds::default();
        let base = build_profile(&sample(400, 32, 5), 8).unwrap();
        let mut window = sample(200, 32, 6);
        for v in window.iter_mut().skip(180) {
            v[30] += 1.0;
        }
        let r = check(&base, &window, &t).unwrap();
        assert_eq!(r.shift.state, "attention");
        assert!(
            r.shift.aligned.iter().all(|a| a.index >= 180),
            "{:?}",
            r.shift.aligned
        );
    }

    #[test]
    fn validity_reports_the_window_where_the_change_starts() {
        let t = EmbeddingThresholds::default();
        let mut vectors = sample(900, 16, 11);
        for v in vectors.iter_mut().skip(700) {
            v[15] += 0.5;
        }
        let verdicts = validity(&vectors, 300, 100, 6, &t).unwrap();
        let first = verdicts.iter().position(|w| w.shift == "attention");
        assert_eq!(first.map(|i| verdicts[i].start), Some(700));
    }

    #[test]
    fn rounding_noise_from_many_identical_vectors_is_not_variance() {
        let t = EmbeddingThresholds::default();
        let base = build_profile(&vec![vec![0.1]; 100_000], 1).unwrap();
        let r = check(&base, &vec![vec![0.1]; 30], &t).unwrap();
        assert_eq!(r.spread.state, "insufficient_data");
        let mut corners = Vec::new();
        for x in [-2.0, 0.0] {
            for y in [0.099, 0.101] {
                corners.extend(vec![vec![x, y]; 10]);
            }
        }
        let p = build_profile(&corners, 2).unwrap();
        let r = check(&p, &vec![vec![0.0, 0.1]; 100_000], &t).unwrap();
        assert_eq!(r.shift.state, "attention", "{:?}", r.shift);
    }

    #[test]
    fn a_rotation_does_not_change_the_shift_verdict() {
        let dim = 384;
        let run = |u: &[f64]| {
            let base: Vec<Vec<f64>> = (0..100)
                .map(|i| {
                    u.iter()
                        .map(|x| if i % 2 == 0 { *x } else { -*x })
                        .collect()
                })
                .collect();
            let window: Vec<Vec<f64>> = base
                .iter()
                .map(|v| v.iter().zip(u).map(|(a, b)| a + 0.4 * b).collect())
                .collect();
            check(
                &build_profile(&base, 16).unwrap(),
                &window,
                &EmbeddingThresholds::default(),
            )
            .unwrap()
            .shift
            .p_value
        };
        let mut axis = vec![0.0; dim];
        axis[0] = 1.0;
        let diagonal = vec![1.0 / (dim as f64).sqrt(); dim];
        let (a, b) = (run(&axis), run(&diagonal));
        assert!((a - b).abs() <= 1e-3 * a.max(b), "{a} vs {b}");
    }

    #[test]
    fn the_large_window_sample_does_not_depend_on_row_order() {
        let dim = 251;
        let one = |x: f64| {
            let mut v = vec![0.0; dim];
            v[0] = x;
            v
        };
        let base: Vec<Vec<f64>> = (0..40)
            .map(|i| one(if i % 2 == 0 { 1.0 } else { -1.0 }))
            .collect();
        let xs = [0.25, 1.25, 0.25, -0.75];
        let window: Vec<Vec<f64>> = (0..1000).map(|i| one(xs[i % 4])).collect();
        let mut rotated = window[1..].to_vec();
        rotated.push(window[0].clone());
        let p = build_profile(&base, 4).unwrap();
        let t = EmbeddingThresholds::default();
        let (a, b) = (
            check(&p, &window, &t).unwrap(),
            check(&p, &rotated, &t).unwrap(),
        );
        assert!(
            (a.shift.p_value - b.shift.p_value).abs() <= 1e-9 * a.shift.p_value.max(1e-300),
            "{} vs {}",
            a.shift.p_value,
            b.shift.p_value
        );
    }

    #[test]
    fn the_sample_keeps_repeated_rows_at_their_frequency_in_any_order() {
        let a = vec![1.0, 0.0, 0.0];
        let b = vec![0.0, 1.0, 0.0];
        let rows: Vec<Vec<f64>> = (0..4000)
            .map(|i| if i % 10 == 0 { b.clone() } else { a.clone() })
            .collect();
        let picked = sample_by_content(&rows);
        let count_b = picked.iter().filter(|&&i| rows[i] == b).count();
        assert!(
            (30..=70).contains(&count_b),
            "{count_b} of 500 rows are the 10% row"
        );
        let reversed: Vec<Vec<f64>> = rows.iter().rev().cloned().collect();
        let again = sample_by_content(&reversed)
            .iter()
            .filter(|&&i| reversed[i] == b)
            .count();
        assert_eq!(count_b, again);
    }

    #[test]
    fn sign_flips_change_the_row_hash() {
        let v: Vec<f64> = (0..64).map(|i| 0.125 * (1.0 + i as f64 / 64.0)).collect();
        let mut flipped = v.clone();
        for x in flipped.iter_mut().take(32) {
            *x = -*x;
        }
        assert_ne!(row_hash(&v), row_hash(&flipped));
    }

    #[test]
    fn rotating_unit_embeddings_keeps_the_shift_p_value() {
        let dim = 3072;
        let unit = |f: &dyn Fn(usize) -> f64| -> Vec<f64> {
            let v: Vec<f64> = (0..dim).map(f).collect();
            let n = norm(&v);
            v.iter().map(|x| x / n).collect()
        };
        let run = |u1: &[f64], u2: &[f64]| {
            let pick = |count: usize, n: usize| -> Vec<Vec<f64>> {
                (0..n)
                    .map(|i| if i < count { u2.to_vec() } else { u1.to_vec() })
                    .collect()
            };
            let p = build_profile(&pick(14, 200), 16).unwrap();
            check(&p, &pick(30, 200), &EmbeddingThresholds::default())
                .unwrap()
                .shift
                .p_value
        };
        let e = |k: usize| unit(&|i| if i == k { 1.0 } else { 0.0 });
        let spread_a = unit(&|i| if i % 2 == 0 { 1.0 } else { -1.0 });
        let spread_b = unit(&|i| if (i / 2) % 2 == 0 { 1.0 } else { -1.0 });
        let (a, b) = (run(&e(0), &e(1)), run(&spread_a, &spread_b));
        assert!((a - b).abs() <= 1e-6 * a.max(b), "{a} vs {b}");
    }

    #[test]
    fn rejects_values_outside_the_supported_range() {
        let tiny = vec![vec![1e-80], vec![-1e-80], vec![2e-80]];
        assert!(matches!(
            build_profile(&tiny, 1),
            Err(EmbeddingDriftError::OutOfRange(_))
        ));
        let huge = vec![vec![1e31], vec![0.0], vec![1.0]];
        assert!(matches!(
            build_profile(&huge, 1),
            Err(EmbeddingDriftError::OutOfRange(_))
        ));
        assert!(build_profile(&vec![vec![0.0]; 3], 1).is_ok());
    }

    #[test]
    fn subnormal_products_do_not_stall_the_eigensolver() {
        let v = vec![
            vec![1.0, 0.0, 0.0],
            vec![1.0, 4e-81, -2e-81],
            vec![1.0, 2e-81, 4e-81],
        ];
        let p = build_profile(&v, 2).unwrap();
        assert!(p
            .components
            .iter()
            .all(|c| c.value.is_finite() && c.residual.is_finite()));
        let tiny = vec![
            vec![1.0, 0.0, 0.0],
            vec![1.0, 4e-82, -2e-82],
            vec![1.0, 2e-82, 4e-82],
        ];
        let p = build_profile(&tiny, 2).unwrap();
        let top = &p.components[0];
        assert!((top.value - 1e-163).abs() <= 1e-6 * 1e-163, "{}", top.value);
        assert!(top.residual <= 1e-6 * top.value, "{}", top.residual);
    }

    #[test]
    fn validity_with_a_window_longer_than_the_stream_has_no_windows() {
        let v = sample(10, 2, 1);
        let out = validity(&v, 5, usize::MAX, 2, &EmbeddingThresholds::default()).unwrap();
        assert!(out.is_empty());
    }

    #[test]
    fn residuals_are_measured_not_assumed() {
        let mut v = Vec::new();
        for s in [1.0, -1.0] {
            v.push(vec![s * 1_000_000.000_001, 0.0]);
            v.push(vec![0.0, s * 1_000_000.0]);
        }
        let p = build_profile(&v, 2).unwrap();
        let refs: Vec<&Vec<f64>> = v.iter().collect();
        let data = Centered::new(&refs, &p.centroid);
        for c in &p.components {
            let cv = data.covariance_times(&c.direction);
            let r: Vec<f64> = cv
                .iter()
                .zip(&c.direction)
                .map(|(a, d)| a - c.value * d)
                .collect();
            assert!(norm(&r) > 0.1);
            assert!(
                (c.residual - norm(&r)).abs() <= 1e-3 * norm(&r),
                "{} vs {}",
                c.residual,
                norm(&r)
            );
        }
    }

    #[test]
    fn a_large_constant_offset_does_not_hide_a_spread_change() {
        for offset in [1e13, 1e14] {
            let base: Vec<Vec<f64>> = (0..30)
                .map(|i| vec![offset, if i % 2 == 0 { 1.0 } else { -1.0 }])
                .collect();
            let window: Vec<Vec<f64>> = base.iter().map(|v| vec![v[0], 2.0 * v[1]]).collect();
            let p = build_profile(&base, 1).unwrap();
            let r = check(&p, &window, &EmbeddingThresholds::default()).unwrap();
            assert_eq!(r.spread.state, "attention", "offset {offset}");
            assert!((r.spread.ratio - 4.0).abs() < 1e-6, "{}", r.spread.ratio);
        }
    }

    #[test]
    fn sorting_the_window_does_not_change_the_shift() {
        let (t, r) = (1e-15, 1e-11);
        let quad = [[0.1 + t, r], [0.1 + t, -r], [0.1 - t, r], [0.1 - t, -r]];
        let rows: Vec<Vec<f64>> = (0..1000)
            .map(|i| {
                let mut v = quad[i % 4].to_vec();
                v.extend(std::iter::repeat(0.0).take(249));
                v
            })
            .collect();
        let p = build_profile(&rows, 2).unwrap();
        let mut sorted = rows.clone();
        sorted.sort_by(|a, b| cmp_rows(a, b));
        let th = EmbeddingThresholds::default();
        let a = check(&p, &rows, &th).unwrap().shift;
        let b = check(&p, &sorted, &th).unwrap().shift;
        assert_eq!(a.state, b.state);
        assert!(
            (a.p_value - b.p_value).abs() <= 1e-6,
            "{} vs {}",
            a.p_value,
            b.p_value
        );
    }

    #[test]
    fn rejects_thresholds_out_of_range() {
        let base: Vec<Vec<f64>> = (0..30)
            .map(|i| vec![if i % 2 == 0 { 1.0 } else { -1.0 }])
            .collect();
        let p = build_profile(&base, 1).unwrap();
        for t in [
            EmbeddingThresholds {
                alpha: -0.01,
                ..Default::default()
            },
            EmbeddingThresholds {
                alpha: 1.5,
                ..Default::default()
            },
            EmbeddingThresholds {
                spread_change: -1.0,
                ..Default::default()
            },
            EmbeddingThresholds {
                shift_ratio: f64::NAN,
                ..Default::default()
            },
            EmbeddingThresholds {
                shift_ratio: f64::INFINITY,
                ..Default::default()
            },
        ] {
            assert!(matches!(
                check(&p, &base, &t),
                Err(EmbeddingDriftError::InvalidThreshold(_))
            ));
            assert!(matches!(
                validity(&base[..3], 3, 2, 1, &t),
                Err(EmbeddingDriftError::InvalidThreshold(_))
            ));
        }
    }

    #[test]
    fn equal_variances_with_different_sample_sizes_read_as_no_spread_change() {
        let unit = |i: usize| -> Vec<f64> {
            let mut v = vec![0.0; 64];
            v[i] = 1.0;
            v
        };
        let base: Vec<Vec<f64>> = (0..32).map(unit).collect();
        let window: Vec<Vec<f64>> = (0..64).map(unit).collect();
        let p = build_profile(&base, 2).unwrap();
        let r = check(&p, &window, &EmbeddingThresholds::default()).unwrap();
        assert!((r.spread.ratio - 1.0).abs() < 1e-12, "{}", r.spread.ratio);
        assert!(r.spread.z.abs() < 1e-6, "z {}", r.spread.z);
    }

    #[test]
    fn tiny_variance_is_kept_through_the_power_of_two_scaling() {
        let p = build_profile(&[vec![1.0, 0.0], vec![1.0, 1e-155], vec![1.0, -1e-155]], 2).unwrap();
        assert!(p.trace > 0.0);
        assert!(
            p.components[0].value > 0.5 * p.trace,
            "{} vs trace {}",
            p.components[0].value,
            p.trace
        );
    }

    #[test]
    fn a_large_window_with_equal_variance_reads_as_no_spread_change() {
        let base: Vec<Vec<f64>> = (0..64)
            .map(|i| {
                if i % 2 == 0 {
                    vec![1.0, 0.0, 0.0]
                } else {
                    vec![-1.0, 0.0, 0.0]
                }
            })
            .collect();
        let v = [1.0, 0.125, 1.0 / 64.0];
        let window: Vec<Vec<f64>> = (0..262_144)
            .map(|i| {
                let s = if i % 2 == 0 { 1.0 } else { -1.0 };
                v.iter().map(|x| s * x).collect()
            })
            .collect();
        // 1 + 1/64 + 1/4096 = (64/63) (262143/262144): equal unbiased variances.
        let p = build_profile(&base, 1).unwrap();
        let r = check(&p, &window, &EmbeddingThresholds::default()).unwrap();
        assert!(
            r.spread.p_value > 0.01,
            "z {} p {}",
            r.spread.z,
            r.spread.p_value
        );
    }

    #[test]
    fn validity_rejects_an_empty_window() {
        assert_eq!(
            validity(&sample(10, 2, 1), 5, 0, 2, &EmbeddingThresholds::default()),
            Err(EmbeddingDriftError::EmptyWindow)
        );
    }

    #[test]
    fn rejects_bad_input() {
        assert_eq!(
            build_profile(&[vec![1.0], vec![2.0]], 2),
            Err(EmbeddingDriftError::TooFew(2))
        );
        assert!(matches!(
            build_profile(&[vec![1.0], vec![2.0, 3.0], vec![1.0]], 2),
            Err(EmbeddingDriftError::Ragged { index: 1, .. })
        ));
        assert_eq!(
            build_profile(&[vec![1.0], vec![f64::NAN], vec![1.0]], 2),
            Err(EmbeddingDriftError::NotFinite(1))
        );
    }

    fn scaled(mut v: Vec<Vec<f64>>, k: f64) -> Vec<Vec<f64>> {
        for row in v.iter_mut() {
            for x in row.iter_mut() {
                *x *= k;
            }
        }
        v
    }

    #[test]
    fn a_constant_baseline_is_not_scored_and_stays_finite() {
        let base = build_profile(&vec![vec![1.0]; 30], 4).unwrap();
        let r = check(&base, &vec![vec![1.0]; 30], &EmbeddingThresholds::default()).unwrap();
        assert_eq!(r.spread.state, "insufficient_data");
        assert_eq!(r.shift.state, "insufficient_data");
        let json = serde_json::to_value(&r).unwrap();
        assert!(json["spread"]["ratio"].is_f64(), "{json}");
    }

    #[test]
    fn constant_distances_on_both_sides_still_test_a_spread_change() {
        let pairs = |x: f64| {
            (0..30)
                .map(|i| vec![if i % 2 == 0 { -x } else { x }])
                .collect::<Vec<_>>()
        };
        let r = check(
            &build_profile(&pairs(1.0), 1).unwrap(),
            &pairs(2.0),
            &EmbeddingThresholds::default(),
        )
        .unwrap();
        assert_eq!(r.spread.state, "attention");
        assert!((r.spread.ratio - 4.0).abs() < 1e-9);
    }

    #[test]
    fn narrowing_alone_does_not_flag_a_shift() {
        let t = EmbeddingThresholds::default();
        let mut alarms = 0;
        for seed in 1..41u32 {
            let base = build_profile(&sample(200, 16, seed), 6).unwrap();
            let r = check(&base, &scaled(sample(100, 16, seed + 5000), 0.1), &t).unwrap();
            assert_eq!(r.spread.state, "attention");
            if r.shift.state == "attention" {
                alarms += 1;
            }
        }
        assert!(alarms <= 2, "{alarms} shift alarms in 40 narrowed windows");
    }

    #[test]
    fn a_window_with_no_variance_is_tested_against_the_baseline() {
        let base = build_profile(
            &(0..40)
                .map(|i| vec![if i % 2 == 0 { -1.0 } else { 1.0 }])
                .collect::<Vec<_>>(),
            1,
        )
        .unwrap();
        let r = check(
            &base,
            &vec![vec![10.0]; 30],
            &EmbeddingThresholds::default(),
        )
        .unwrap();
        assert_eq!(r.shift.state, "attention", "{:?}", r.shift);
    }

    #[test]
    fn the_moment_estimate_does_not_depend_on_block_order() {
        let base = build_profile(&sample(300, 2, 21), 2).unwrap();
        let mut spread: Vec<Vec<f64>> = (0..500)
            .map(|i| vec![if i % 3 == 0 { 1.1 } else { -0.9 }, 0.0])
            .collect();
        let constant = vec![vec![0.1, 0.0]; 500];
        let mut swapped = constant.clone();
        swapped.extend(spread.iter().cloned());
        spread.extend(constant);
        let t = EmbeddingThresholds::default();
        let (a, b) = (
            check(&base, &spread, &t).unwrap(),
            check(&base, &swapped, &t).unwrap(),
        );
        assert!(
            (a.shift.p_value - b.shift.p_value).abs() <= 1e-6 * a.shift.p_value.max(1e-300),
            "{} vs {}",
            a.shift.p_value,
            b.shift.p_value
        );
    }

    #[test]
    fn repeated_eigenvalues_each_get_a_direction() {
        // Covariance exactly diag(a, a, b, b): one Lanczos run spans only two
        // directions, so the others need a restart.
        let mut vectors = Vec::new();
        for (axis, x) in [(0, 5.0), (1, 5.0), (2, 0.5), (3, 0.5)] {
            for sign in [1.0, -1.0] {
                let mut v = vec![0.0; 4];
                v[axis] = sign * x;
                vectors.push(v);
            }
        }
        let p = build_profile(&vectors, 4).unwrap();
        let values: Vec<f64> = p.components.iter().map(|c| c.value).collect();
        assert_eq!(values.len(), 4, "{values:?}");
        let a = 50.0 / 7.0;
        let b = 0.5 / 7.0;
        for (got, want) in values.iter().zip([a, a, b, b]) {
            assert!((got - want).abs() < 1e-9, "{values:?}");
        }
        assert!(p.tail_variance.abs() < 1e-12);
    }

    #[test]
    fn with_every_direction_kept_there_is_no_tail_term() {
        let p = build_profile(&sample(60, 6, 31), 6).unwrap();
        assert_eq!(p.components.len(), 6);
        let floor = tail_floor(&p);
        let a: Vec<f64> = (0..6).map(|i| 0.3 * i as f64 - 0.7).collect();
        let pa: Vec<f64> = p.components.iter().map(|c| dot(&c.direction, &a)).collect();
        let direct: f64 = p
            .components
            .iter()
            .zip(&pa)
            .map(|(c, x)| x * x / c.value)
            .sum();
        assert_eq!(weighted_inner(&p, floor, &pa, &a, &pa, &a), direct);
    }

    #[test]
    fn rounding_noise_is_not_variance() {
        let t = EmbeddingThresholds::default();
        let base = build_profile(&vec![vec![0.1]; 48], 1).unwrap();
        let r = check(&base, &vec![vec![0.1]; 48], &t).unwrap();
        assert_eq!(r.spread.state, "insufficient_data");
        assert_eq!(r.shift.state, "insufficient_data");
        let corners: Vec<Vec<f64>> = (0..40)
            .map(|i| {
                vec![
                    if i % 2 == 0 { 1.0 } else { -1.0 },
                    if (i / 2) % 2 == 0 { 0.101 } else { 0.099 },
                ]
            })
            .collect();
        let r = check(
            &build_profile(&corners, 2).unwrap(),
            &vec![vec![1.0, 0.1]; 30],
            &t,
        )
        .unwrap();
        assert_eq!(r.shift.state, "attention", "{:?}", r.shift);
    }

    #[test]
    fn a_degenerate_baseline_reports_finite_numbers_and_no_aligned_records() {
        let base = build_profile(&vec![vec![0.0]; 30], 1).unwrap();
        let window: Vec<Vec<f64>> = (0..30)
            .map(|i| vec![if i % 2 == 0 { 1.0 } else { 3.0 }])
            .collect();
        let r = check(&base, &window, &EmbeddingThresholds::default()).unwrap();
        assert_eq!(r.shift.state, "insufficient_data");
        assert!(r.shift.aligned.is_empty());
        let json = serde_json::to_value(&r).unwrap();
        for key in ["ratio", "scale", "df", "statistic"] {
            assert!(json["shift"][key].is_f64(), "{key}: {json}");
        }
    }

    #[test]
    fn tiny_constant_distances_still_test_a_spread_change() {
        let pairs = |x: f64| {
            (0..30)
                .map(|i| vec![if i % 2 == 0 { -x } else { x }])
                .collect::<Vec<_>>()
        };
        let base = build_profile(&pairs(1e-29), 1).unwrap();
        let r = check(&base, &pairs(2e-29), &EmbeddingThresholds::default()).unwrap();
        assert_eq!(r.spread.state, "attention", "{:?}", r.spread);
    }

    #[test]
    fn rotating_a_large_window_keeps_its_verdict() {
        let base: Vec<Vec<f64>> = (0..1000)
            .map(|i| {
                vec![
                    if i % 2 == 0 { 1.0 } else { -1.0 },
                    if (i / 2) % 2 == 0 { 1.0 } else { -1.0 },
                ]
            })
            .collect();
        let profile = build_profile(&base, 2).unwrap();
        let xs = [1.12, 0.12, -0.88, 0.12];
        let window: Vec<Vec<f64>> = (0..1000).map(|i| vec![xs[i % 4], 0.0]).collect();
        let mut rotated = window[1..].to_vec();
        rotated.push(window[0].clone());
        let t = EmbeddingThresholds::default();
        let (a, b) = (
            check(&profile, &window, &t).unwrap(),
            check(&profile, &rotated, &t).unwrap(),
        );
        assert!(
            (a.shift.p_value - b.shift.p_value).abs() <= 1e-9 * a.shift.p_value,
            "{} vs {}",
            a.shift.p_value,
            b.shift.p_value
        );
    }

    #[test]
    fn restarts_reach_past_the_data_rank() {
        let rows = vec![
            vec![1.0, 1.0, 1.0, 0.0],
            vec![1.0, -1.0, -1.0, 0.0],
            vec![-1.0, 1.0, -1.0, 0.0],
            vec![-1.0, -1.0, 1.0, 0.0],
        ];
        let p = build_profile(&rows, 3).unwrap();
        let values: Vec<f64> = p.components.iter().map(|c| c.value).collect();
        assert_eq!(values.len(), 3);
        assert!(
            values.iter().all(|v| (v - 4.0 / 3.0).abs() < 1e-9),
            "{values:?}"
        );
    }

    #[test]
    fn an_inconsistent_profile_is_rejected_not_indexed() {
        let mut p = build_profile(&sample(40, 3, 41), 2).unwrap();
        p.components[0].direction.pop();
        assert!(matches!(
            check(&p, &sample(40, 3, 42), &EmbeddingThresholds::default()),
            Err(EmbeddingDriftError::InvalidProfile(_))
        ));
        let mut q = build_profile(&sample(40, 3, 41), 2).unwrap();
        q.centroid.push(0.0);
        assert!(matches!(
            check(&q, &sample(40, 3, 42), &EmbeddingThresholds::default()),
            Err(EmbeddingDriftError::InvalidProfile(_))
        ));
    }
}

#[cfg(test)]
mod calibration {
    use super::*;

    fn sample(n: usize, dim: usize, seed: u32, alpha: f64) -> Vec<Vec<f64>> {
        let mut rng = XorShift32(seed);
        (0..n)
            .map(|_| {
                (0..dim)
                    .map(|i| {
                        let mut s = 0.0;
                        for _ in 0..12 {
                            s += rng.centered();
                        }
                        s * ((i + 1) as f64).powf(-alpha)
                    })
                    .collect()
            })
            .collect()
    }

    #[test]
    fn print_null_calibration() {
        let t = EmbeddingThresholds::default();
        for &(nb, nw, dim, alpha, k) in &[
            (300, 200, 32, 0.6, 8),
            (200, 100, 256, 0.6, 16),
            (200, 100, 256, 0.3, 16),
            (500, 100, 384, 1.0, 16),
        ] {
            let trials = 200;
            let (mut sum_ratio, mut p01, mut p05, mut sp01, mut attn) = (0.0, 0, 0, 0, 0);
            for seed in 1..=trials as u32 {
                let base = build_profile(&sample(nb, dim, seed, alpha), k).unwrap();
                let r = check(&base, &sample(nw, dim, seed + 100_000, alpha), &t).unwrap();
                assert!(r.shift.ratio.is_finite());
                assert!((0.0..=1.0).contains(&r.shift.p_value));
                assert!((0.0..=1.0).contains(&r.spread.p_value));
                sum_ratio += r.shift.ratio;
                if r.shift.p_value < 0.01 {
                    p01 += 1;
                }
                if r.shift.p_value < 0.05 {
                    p05 += 1;
                }
                if r.spread.p_value < 0.01 {
                    sp01 += 1;
                }
                if r.shift.state == "attention" || r.spread.state == "attention" {
                    attn += 1;
                }
            }
            println!("nb={nb} nw={nw} d={dim} a={alpha} k={k}: mean shift ratio {:.3}, shift p<.01 {}/{trials}, p<.05 {}/{trials}, spread p<.01 {}/{trials}, attention {}/{trials}",
                     sum_ratio / trials as f64, p01, p05, sp01, attn);
        }
    }
}
