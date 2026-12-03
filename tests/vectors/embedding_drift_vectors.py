"""Generate or check ``embedding_drift.json``, the cross-language vectors for
embedding drift.

Inputs are seeded synthetic vectors rounded to 6 decimals. Expected profiles
and checks come from the Rust kernel through ``briefcase._native``, so this
script needs the built extension. The Rust tests, the binding tests and the
TypeScript suite (``js/runtime/test/embedding-drift.test.ts``) assert the same
numbers within a relative tolerance of 1e-9.

    python tests/vectors/embedding_drift_vectors.py            # check
    python tests/vectors/embedding_drift_vectors.py --write    # regenerate
"""

from __future__ import annotations

import json
import math
import random
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

PATH = Path(__file__).with_name("embedding_drift.json")
RTOL = 1e-9
ATOL = 1e-12
THRESHOLDS = {"min_n": 30, "alpha": 0.01, "spread_change": 0.25, "shift_ratio": 1.5, "top": 3}


def _draw(rng: random.Random, n: int, dim: int, scale: float = 1.0,
          offset: Optional[List[float]] = None, share: float = 1.0,
          decay: float = 0.8) -> List[List[float]]:
    out = []
    for _ in range(n):
        v = [0.3 + rng.gauss(0.0, scale / (1 + i) ** decay) for i in range(dim)]
        if offset is not None and rng.random() < share:
            v = [a + b for a, b in zip(v, offset)]
        out.append([round(x, 6) for x in v])
    return out


def _unit(dim: int, i: int, length: float) -> List[float]:
    v = [0.0] * dim
    v[i] = length
    return v


def cases() -> List[Dict[str, Any]]:
    out = []
    rng = random.Random(20261202)
    base = _draw(rng, 80, 12)
    out.append({"name": "null", "components": 4, "baseline": base, "window": _draw(rng, 50, 12)})
    out.append({"name": "narrowed", "components": 4, "baseline": base,
                "window": _draw(rng, 50, 12, scale=0.5)})
    out.append({"name": "rare-shift-slice", "components": 4, "baseline": base,
                "window": _draw(rng, 50, 12, offset=_unit(12, 11, 1.5), share=0.2)})
    small = _draw(rng, 60, 6)
    out.append({"name": "all-directions-kept", "components": 8, "baseline": small,
                "window": _draw(rng, 40, 6, offset=_unit(6, 0, 0.3))})
    out.append({"name": "window-over-moment-sample", "components": 3, "baseline": small,
                "window": _draw(rng, 520, 6)})
    # Flat spectrum, 22 Lanczos steps in 40 dimensions: Ritz pairs depend on the start vector.
    wide = _draw(rng, 60, 40, decay=0.0)
    out.append({"name": "partial-krylov", "components": 2, "baseline": wide,
                "window": _draw(rng, 40, 40, decay=0.0)})
    # Edge branches: constant squared distances, a window with no variance,
    # an exactly repeated spectrum (Lanczos restart) and a constant baseline.
    pm = [[x if i % 2 == 0 else -x] for i, x in enumerate([1.0] * 30)]
    out.append({"name": "constant-distances", "components": 1, "baseline": pm,
                "window": [[2.0 * v[0]] for v in pm]})
    out.append({"name": "window-without-variance", "components": 1, "baseline": pm + pm[:10],
                "window": [[10.0]] * 30})
    axes = []
    for _ in range(8):
        for axis, x in ((0, 5.0), (1, 5.0), (2, 0.5), (3, 0.5)):
            for sign in (1.0, -1.0):
                v = [0.0] * 4
                v[axis] = sign * x
                axes.append(v)
    out.append({"name": "repeated-eigenvalues", "components": 4, "baseline": axes,
                "window": _draw(rng, 40, 4)})
    out.append({"name": "constant-baseline", "components": 2, "baseline": [[1.0, 2.0]] * 30,
                "window": [[1.0, 2.0]] * 30})
    tiny = [[1e-29 if i % 2 == 0 else -1e-29] for i in range(30)]
    out.append({"name": "tiny-constant-distances", "components": 1, "baseline": tiny,
                "window": [[2.0 * v[0]] for v in tiny]})
    out.append({"name": "zero-baseline-varied-window", "components": 1, "baseline": [[0.0]] * 30,
                "window": [[1.0 if i % 2 == 0 else 3.0] for i in range(30)]})
    corners = [[1.0 if i % 2 == 0 else -1.0, 0.101 if (i // 2) % 2 == 0 else 0.099]
               for i in range(40)]
    out.append({"name": "rounding-only-window-variance", "components": 2, "baseline": corners,
                "window": [[1.0, 0.1]] * 30})
    out.append({"name": "restart-past-rank", "components": 3,
                "baseline": [[1.0, 1.0, 1.0, 0.0], [1.0, -1.0, -1.0, 0.0],
                             [-1.0, 1.0, -1.0, 0.0], [-1.0, -1.0, 1.0, 0.0]],
                "window": _draw(rng, 40, 4)})
    xs = [1.12, 0.12, -0.88, 0.12]
    out.append({"name": "large-window-exact-moments", "components": 1,
                "baseline": _draw(rng, 200, 2),
                "window": [[xs[i % 4], round(0.01 * (i % 7), 6)] for i in range(1001)]})
    # Exactly tied leading variances: both runtimes must keep the same direction.
    ties = []
    for _ in range(5):
        for axis, x in ((0, 1.0), (1, 1.0), (2, 0.125), (3, 0.125)):
            for sign in (-1.0, 1.0):
                v = [0.0] * 4
                v[axis] = sign * x
                ties.append(v)
    out.append({"name": "tied-pair", "components": 1, "baseline": ties,
                "window": [[a + (0.35 if i == 0 else 0.0) for i, a in enumerate(v)] for v in ties]})
    # Equal variances, different sample sizes: spread's z must not read a difference.
    units = [[1.0 if j == i else 0.0 for j in range(64)] for i in range(64)]
    out.append({"name": "equal-variance-different-n", "components": 2, "baseline": units[:32],
                "window": units})
    # Sampled second moment (m > 500 and m * d > 500 * 500): the window cycles
    # through a few rows, stored once as "window_cycle" and expanded to "window_n".
    cycle_rng = random.Random(99)
    cycle = [[round(cycle_rng.gauss(0.0, 1.0), 6) if j < 8 else 0.0 for j in range(501)]
             for _ in range(7)]
    sparse = [v + [0.0] * 493 for v in _draw(rng, 60, 8)]
    out.append({"name": "sampled-moments", "components": 4, "baseline": sparse,
                "window_cycle": cycle, "window_n": 600})
    return out


def window_of(case: Dict[str, Any]) -> List[List[float]]:
    if "window_cycle" in case:
        cycle = case["window_cycle"]
        return [cycle[i % len(cycle)] for i in range(case["window_n"])]
    return case["window"]


def validity_case() -> Dict[str, Any]:
    rng = random.Random(7)
    stream = _draw(rng, 80, 8) + _draw(rng, 80, 8) + _draw(rng, 80, 8, offset=_unit(8, 7, 1.0))
    return {"name": "stream-changes-at-160", "components": 3, "baseline_n": 80, "window_n": 40,
            "vectors": stream}


def build() -> Dict[str, Any]:
    from briefcase import _native

    thresholds = json.dumps(THRESHOLDS)
    checks = []
    for case in cases():
        profile = _native.embedding_profile(case["baseline"], case["components"])
        result = _native.embedding_check(profile, window_of(case), thresholds)
        checks.append({**case, "profile": json.loads(profile), "check": json.loads(result)})
    v = validity_case()
    stream, bn, wn = v["vectors"], v["baseline_n"], v["window_n"]
    profile = _native.embedding_profile(stream[:bn], v["components"])
    windows = []
    for start in range(bn, len(stream) - wn + 1, wn):
        r = json.loads(_native.embedding_check(profile, stream[start:start + wn], thresholds))
        windows.append({"start": start, "end": start + wn, "spread": r["spread"]["state"],
                        "shift": r["shift"]["state"]})
    return {
        "description": (
            "Cross-language vectors for embedding drift: briefcase_core::embedding_drift (Rust, "
            "also behind briefcase._native) and @briefcase-ai/runtime/drift (TypeScript). "
            "Generated by tests/vectors/embedding_drift_vectors.py; compare floats with "
            f"rtol {RTOL} and atol {ATOL}."),
        "thresholds": THRESHOLDS,
        "checks": checks,
        "validity": {**v, "windows": windows},
    }


def close(expected: Any, actual: Any, path: str = "$") -> List[str]:
    """Paths where ``actual`` differs from ``expected`` beyond the tolerance."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict) or set(expected) != set(actual):
            return [f"{path}: keys differ"]
        return [m for k in expected for m in close(expected[k], actual[k], f"{path}.{k}")]
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(expected) != len(actual):
            return [f"{path}: lengths differ"]
        return [m for i, (a, b) in enumerate(zip(expected, actual)) for m in close(a, b, f"{path}[{i}]")]
    if isinstance(expected, float) and not isinstance(expected, bool):
        if isinstance(actual, (int, float)) and math.isclose(expected, actual, rel_tol=RTOL, abs_tol=ATOL):
            return []
        return [f"{path}: expected {expected!r}, got {actual!r}"]
    return [] if expected == actual else [f"{path}: expected {expected!r}, got {actual!r}"]


def main(argv: List[str]) -> int:
    data = build()
    if "--write" in argv:
        PATH.write_text(json.dumps(data, separators=(",", ":")) + "\n", encoding="utf-8")
        print(f"wrote {PATH} ({len(data['checks'])} checks, 1 validity stream)")
        return 0
    problems = close(json.loads(PATH.read_text(encoding="utf-8")), data)
    for line in problems[:20]:
        print(line)
    if problems:
        print(f"{len(problems)} difference(s); regenerate with --write if the change is intended")
        return 1
    print(f"{PATH.name} matches the kernel")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
