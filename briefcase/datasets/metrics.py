"""Probability metrics and a paired bootstrap for comparing two targets.

Pure Python. Predictions are probabilities in [0, 1]; labels are 0 or 1.
Every metric takes optional per-case weights, which is how a bootstrap
resample is evaluated without copying the data: a case drawn k times has
weight k.
"""

from __future__ import annotations

import math
import random
from typing import Any, Dict, List, Optional, Sequence

_CLIP = 1e-15


def _weights(n: int, weights: Optional[Sequence[float]]) -> Sequence[float]:
    return [1.0] * n if weights is None else weights


def auc(preds: Sequence[float], labels: Sequence[int], weights: Optional[Sequence[float]] = None,
        order: Optional[Sequence[int]] = None) -> Optional[float]:
    """Area under the ROC curve (Mann-Whitney, ties count one half). ``None``
    when one class has no weight. ``order`` is the case indices sorted by
    prediction; pass it to skip the sort when calling repeatedly."""
    w = _weights(len(preds), weights)
    idx = order if order is not None else sorted(range(len(preds)), key=preds.__getitem__)
    neg_below = 0.0
    num = 0.0
    pos_total = 0.0
    i = 0
    n = len(idx)
    while i < n:
        j = i
        wp = wn = 0.0
        value = preds[idx[i]]
        while j < n and preds[idx[j]] == value:
            k = idx[j]
            if labels[k]:
                wp += w[k]
            else:
                wn += w[k]
            j += 1
        num += wp * (neg_below + 0.5 * wn)
        neg_below += wn
        pos_total += wp
        i = j
    if pos_total == 0 or neg_below == 0:
        return None
    return num / (pos_total * neg_below)


def brier(preds: Sequence[float], labels: Sequence[int], weights: Optional[Sequence[float]] = None,
          order: Optional[Sequence[int]] = None) -> Optional[float]:
    """Weighted mean of (prediction - label)^2."""
    w = _weights(len(preds), weights)
    total = math.fsum(w)
    if total == 0:
        return None
    return math.fsum(wi * (p - y) ** 2 for wi, p, y in zip(w, preds, labels)) / total


def logloss(preds: Sequence[float], labels: Sequence[int], weights: Optional[Sequence[float]] = None,
            order: Optional[Sequence[int]] = None) -> Optional[float]:
    """Weighted mean negative log-likelihood, predictions clipped to [1e-15, 1 - 1e-15]."""
    w = _weights(len(preds), weights)
    total = math.fsum(w)
    if total == 0:
        return None

    def term(p: float, y: int) -> float:
        p = min(max(p, _CLIP), 1 - _CLIP)
        return -math.log(p if y else 1 - p)

    return math.fsum(wi * term(p, y) for wi, p, y in zip(w, preds, labels)) / total


#: name -> (function, higher is better)
METRICS: Dict[str, Any] = {"auc": (auc, True), "brier": (brier, False), "logloss": (logloss, False)}


def _scalar(value: Any) -> Any:
    """A NumPy-style scalar (``np.float32``, ``np.int64``, ``np.bool_``) as the Python value."""
    if getattr(value, "shape", None) == () and callable(getattr(value, "item", None)):
        return value.item()
    return value


def as_probability(value: Any) -> Optional[float]:
    """A prediction read from a target's output: a number, or a dict's
    ``probability`` or ``score``. ``None`` when it is neither, or outside [0, 1]."""
    if isinstance(value, dict):
        value = value.get("probability", value.get("score"))
    value = _scalar(value)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if 0.0 <= value <= 1.0 and math.isfinite(value) else None


def as_label(value: Any) -> Optional[int]:
    """A 0/1 label from a reference: a bool, 0 or 1. ``None`` otherwise."""
    value = _scalar(value)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)) and value in (0, 1):
        return int(value)
    return None


def score(name: str, preds: Sequence[float], labels: Sequence[int]) -> Optional[float]:
    fn, _ = METRICS[name]
    return fn(preds, labels)


def _quantile(sorted_values: List[float], q: float) -> float:
    pos = q * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def check_design(labels: Sequence[int], metric: str, clusters: Optional[Sequence[Any]] = None) -> None:
    """Raise ``ValueError`` when the cases cannot give a bootstrap interval:
    fewer than 2 resampling units (cases, or clusters), or for AUC each class
    confined to a single unit, which fixes the ranking in every draw."""
    if clusters is not None and len(clusters) != len(labels):
        raise ValueError(f"clusters has {len(clusters)} entries for {len(labels)} labels")
    groups: Dict[Any, List[int]] = {}
    for i, key in enumerate(clusters if clusters is not None else range(len(labels))):
        groups.setdefault(key, []).append(i)
    unit = "clusters" if clusters is not None else "cases"
    if len(groups) < 2:
        raise ValueError(f"the bootstrap needs at least 2 {unit}, got {len(groups)}")
    if METRICS[metric][1]:
        missing = [cls for cls in (0, 1) if cls not in labels]
        if missing:
            raise ValueError(f"{metric} needs both classes; no case has label {missing[0]}")
        holding = [sum(1 for g in groups.values() if any(labels[i] == cls for i in g)) for cls in (0, 1)]
        if max(holding) < 2:
            raise ValueError(f"{metric} needs at least 2 {unit} holding one of the classes; each class sits "
                             f"in a single {unit[:-1]}, so every draw ranks the same")


def paired_bootstrap(candidate: Sequence[float], baseline: Sequence[float], labels: Sequence[int],
                     metric: str, *, resamples: int = 1000, seed: int = 0, ci: float = 0.95,
                     clusters: Optional[Sequence[Any]] = None) -> Dict[str, Any]:
    """Gain of ``candidate`` over ``baseline`` on the same cases, with a
    percentile bootstrap interval. Gain is positive when the candidate is
    better: higher AUC, lower Brier or log loss. Each resample draws cases
    (or whole ``clusters``, when given) with replacement and scores both
    targets on the same draw. Draws where the metric is undefined (one class
    only) are skipped and counted out of ``resamples_used``. Raises
    ``ValueError`` when the design cannot give an interval: fewer than 2
    units (cases or clusters), for AUC each class in a single unit, fewer than
    2 resamples, or fewer than 2 usable draws."""
    if not (len(candidate) == len(baseline) == len(labels)):
        raise ValueError("candidate, baseline and labels must have one entry per case")
    if clusters is not None and len(clusters) != len(labels):
        raise ValueError("clusters must have one entry per case")
    if not 0 < ci < 1:
        raise ValueError(f"ci must be between 0 and 1, got {ci!r}")
    if resamples < 2:
        raise ValueError(f"resamples must be at least 2, got {resamples!r}")
    fn, higher = METRICS[metric]
    sign = 1.0 if higher else -1.0
    n = len(labels)
    order_c = sorted(range(n), key=candidate.__getitem__)
    order_b = sorted(range(n), key=baseline.__getitem__)

    def gain(weights: Optional[List[float]]) -> Optional[float]:
        a = fn(candidate, labels, weights, order_c)
        b = fn(baseline, labels, weights, order_b)
        return None if a is None or b is None else sign * (a - b)

    point = gain(None)
    if point is None:
        raise ValueError(f"{metric} is undefined on these cases (both classes must be present)")
    if clusters is None:
        groups: List[List[int]] = [[i] for i in range(n)]
    else:
        members: Dict[Any, List[int]] = {}
        for i, key in enumerate(clusters):
            members.setdefault(key, []).append(i)
        groups = list(members.values())
    m = len(groups)
    check_design(labels, metric, clusters)
    rng = random.Random(seed)
    deltas: List[float] = []
    for _ in range(resamples):
        weights = [0.0] * n
        for g in rng.choices(range(m), k=m):
            for i in groups[g]:
                weights[i] += 1.0
        d = gain(weights)
        if d is not None:
            deltas.append(d)
    if len(deltas) < 2:
        raise ValueError(f"only {len(deltas)} of {resamples} resamples had both classes; an interval needs "
                         f"at least 2. Add resamples or cases of the rarer class")
    deltas.sort()
    tail = (1 - ci) / 2
    return {"metric": metric, "gain": point, "lo": _quantile(deltas, tail), "hi": _quantile(deltas, 1 - tail),
            "ci": ci, "resamples": resamples, "resamples_used": len(deltas), "seed": seed,
            "cases": n, "clusters": None if clusters is None else m}


def metric_names() -> List[str]:
    return sorted(METRICS)
