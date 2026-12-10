"""Missingness that predicts the label.

A feature can carry the outcome through *whether* it is blank, not through the
value it holds: history columns built from a snapshot taken after the outcome
window are often blank exactly for the records whose state changed. Each column
looks historic, so a check on column names or timestamps cannot see it. This
module scores each column's blank indicator against 0/1 labels with AUC and
flags the columns, and the groups of columns that go blank together, whose
indicator separates the classes.

Pure Python. A value is missing when it is ``None``, a float NaN, a blank
string, or (for records) an absent key.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from briefcase.datasets.metrics import as_label, auc

DEFAULT_THRESHOLD = 0.05


def is_missing(value: Any) -> bool:
    """``None``, a float NaN, or a string that is empty after stripping."""
    if value is None:
        return True
    if isinstance(value, float):
        return math.isnan(value)
    if isinstance(value, str):
        return not value.strip()
    try:  # NumPy and pandas scalars
        return bool(value != value)
    except (TypeError, ValueError):
        return False


def _masks(data: Any) -> Tuple[Dict[str, List[int]], int]:
    """Column name to 0/1 missing indicator. ``data`` is a sequence of record
    mappings, or a mapping (or DataFrame) of column name to values."""
    if hasattr(data, "items") and not isinstance(data, Sequence):
        columns = {str(k): list(v) for k, v in data.items()}
        lengths = {len(v) for v in columns.values()}
        if len(lengths) > 1:
            raise ValueError(f"columns have different lengths: {sorted(lengths)}")
        n = lengths.pop() if lengths else 0
        return {k: [int(is_missing(x)) for x in v] for k, v in columns.items()}, n
    rows = list(data)
    names: Dict[str, None] = {}
    for i, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise ValueError(f"row {i} is a {type(row).__name__}, not a mapping of column to value")
        names.update(dict.fromkeys(str(k) for k in row))
    return {k: [int(is_missing(row.get(k))) for row in rows] for k in names}, len(rows)


def _auc_se(a: float, n_pos: int, n_neg: int) -> float:
    """Hanley and McNeil's standard error of an AUC; approximate for a binary score."""
    q1, q2 = a / (2 - a), 2 * a * a / (1 + a)
    var = (a * (1 - a) + (n_pos - 1) * (q1 - a * a) + (n_neg - 1) * (q2 - a * a)) / (n_pos * n_neg)
    return math.sqrt(max(var, 0.0))


def _score(mask: List[int], labels: List[int], n_pos: int, n_neg: int, threshold: float) -> Dict[str, Any]:
    missing = sum(mask)
    out: Dict[str, Any] = {"missing": missing, "auc": None, "gap": None, "se": None, "direction": None,
                           "flagged": False}
    if missing in (0, len(mask)):
        return out
    a = auc([float(m) for m in mask], labels)
    if a is None:
        return out
    gap, se = abs(a - 0.5), _auc_se(a, n_pos, n_neg)
    out.update(auc=a, gap=gap, se=se, direction=f"blank means label {1 if a > 0.5 else 0}",
               flagged=gap > threshold and gap > 2 * se)
    return out


def missingness_report(data: Any, labels: Iterable[Any], *, threshold: float = DEFAULT_THRESHOLD) -> Dict[str, Any]:
    """Score each column's blank indicator against ``labels`` (0/1).

    A column is flagged when ``|AUC - 0.5|`` exceeds ``threshold`` and twice
    its standard error, so a small gap on few cases is not. Columns whose
    indicators are identical form a group: they go blank together, as a block
    from one source does. Columns never or always blank are listed unscored.

    Returns ``{"cases", "positives", "threshold", "columns", "groups",
    "flagged"}``; ``columns`` and ``groups`` are sorted by gap, largest first,
    and ``flagged`` is the sorted names of flagged columns."""
    if not (isinstance(threshold, (int, float)) and 0 <= threshold < 0.5):
        raise ValueError(f"threshold must be in [0, 0.5), got {threshold!r}")
    masks, n = _masks(data)
    raw = list(labels)
    if len(raw) != n:
        raise ValueError(f"{len(raw)} labels for {n} rows")
    ys: List[int] = []
    for i, value in enumerate(raw):
        y = as_label(value)
        if y is None:
            raise ValueError(f"label {i} is {value!r}; labels must be 0 or 1")
        ys.append(y)
    n_pos = sum(ys)
    if n_pos in (0, n):
        raise ValueError("labels need both classes")
    n_neg = n - n_pos

    columns = [{"column": name, **_score(mask, ys, n_pos, n_neg, threshold)} for name, mask in masks.items()]
    by_mask: Dict[Tuple[int, ...], List[str]] = {}
    for name, mask in masks.items():
        if 0 < sum(mask) < n:
            by_mask.setdefault(tuple(mask), []).append(name)
    groups = [{"columns": sorted(names), **_score(list(mask), ys, n_pos, n_neg, threshold)}
              for mask, names in by_mask.items() if len(names) > 1]

    def order(item: Dict[str, Any]) -> Tuple[float, str]:
        gap: Optional[float] = item["gap"]
        return (-(gap if gap is not None else -1.0), str(item.get("column") or item["columns"][0]))

    columns.sort(key=order)
    groups.sort(key=order)
    return {"cases": n, "positives": n_pos, "threshold": threshold, "columns": columns, "groups": groups,
            "flagged": sorted(c["column"] for c in columns if c["flagged"])}
