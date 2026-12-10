"""Missingness that predicts the label.

A feature can carry the outcome through *whether* it is blank, not through the
value it holds: history columns built from a snapshot taken after the outcome
window are often blank for exactly the records whose state did or did not
change. Each column looks historic, so a check on column names or timestamps
cannot see it. This module compares each column's blank rate between the two
label classes and flags the columns, and the groups of columns that go blank
together, whose blanks separate the classes.

It is a screen, not a proof: it reads blanks only, so a feature derived from
the blank pattern before the check, or a blank filled, scaled or recoded into
a value, is not seen. Run it on source fields, before deriving features.

Pure Python. A value is missing when it is ``None``, a float NaN, pandas
``NA``/``NaT``, ``numpy.ma.masked``, a blank string, or (for records) an absent key.
"""

from __future__ import annotations

import math
from decimal import Decimal
from typing import AbstractSet, Any, Collection, Dict, Hashable, Iterable, List, Mapping, Optional, Sequence, Tuple

from briefcase.datasets.metrics import as_label

DEFAULT_THRESHOLD = 0.05
DEFAULT_ALPHA = 0.01


def _is_container(value: Any) -> bool:
    """True for an array (``ndim`` above 0, or a non-empty ``shape``) or any other collection;
    False for scalars, including NumPy 0-d values."""
    try:
        ndim = getattr(value, "ndim", None)
        shape = getattr(value, "shape", None)
    except Exception:  # an attribute lookup that fails says nothing about the value
        ndim = shape = None
    if isinstance(ndim, int) and not isinstance(ndim, bool):
        return ndim != 0
    if isinstance(shape, tuple):
        return len(shape) != 0
    return isinstance(value, Collection)


def is_missing(value: Any) -> bool:
    """``None``, a NaN, pandas ``NA``/``NaT``, ``numpy.ma.masked``, or a string empty after stripping."""
    if value is None:
        return True
    if isinstance(value, float):
        return math.isnan(value)
    if isinstance(value, str):
        return not value.strip()
    if type(value).__name__ in ("NAType", "NaTType", "MaskedConstant"):  # pandas NA/NaT, numpy.ma.masked
        return True
    if isinstance(value, Decimal):  # a signalling NaN cannot be compared
        return value.is_nan()
    if _is_container(value):  # an array or list held in a cell is a value, even of one NaN
        return False
    try:  # NumPy scalars and NaT
        return bool(value != value)
    except (TypeError, ValueError, ArithmeticError):
        return False


def _values(v: Any, what: str) -> List[Any]:
    """The values of one column (or of the labels), refusing text, buffers, mappings, sets, 2-D
    tables and non-iterables; an error raised while iterating propagates."""
    shape = getattr(v, "shape", None)
    ndim = getattr(v, "ndim", len(shape) if isinstance(shape, tuple) else 1)
    not_column = ValueError(f"{what} is a {type(v).__name__}, not a list of values")
    if isinstance(v, (str, bytes, bytearray, memoryview, Mapping, AbstractSet)) or ndim != 1:
        raise not_column
    try:
        values = iter(v)
    except TypeError:
        raise not_column from None
    return list(values)


def _masks(data: Any) -> Tuple[Dict[str, List[int]], int]:
    """Column name to 0/1 missing indicator. ``data`` is a sequence of record
    mappings, or a mapping (or DataFrame) of column name to values."""
    if callable(getattr(data, "items", None)) and not isinstance(data, Sequence):
        columns: Dict[str, List[Any]] = {}
        for k, v in data.items():
            if str(k) in columns:
                raise ValueError(f"two columns are both named {str(k)!r}")
            columns[str(k)] = _values(v, f"column {str(k)!r}")
        lengths = {len(v) for v in columns.values()}
        if len(lengths) > 1:
            raise ValueError(f"columns have different lengths: {sorted(lengths)}")
        shape = getattr(data, "shape", None)  # a DataFrame with no columns still has rows
        n = lengths.pop() if lengths else (int(shape[0]) if shape else 0)
        return {k: [int(is_missing(x)) for x in v] for k, v in columns.items()}, n
    rows = list(data)
    keys: Dict[Tuple[str, Hashable], str] = {}  # the name too: 1 == True and (1,) == (True,)
    for i, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise ValueError(f"row {i} is a {type(row).__name__}, not a mapping of column to value")
        for k in row:
            key = (str(k), k)
            if key not in keys and str(k) in keys.values():
                raise ValueError(f"two columns are both named {str(k)!r}")
            keys.setdefault(key, str(k))
    typed = [{(str(k), k): v for k, v in row.items()} for row in rows]
    return {name: [int(is_missing(row.get(key))) for row in typed] for key, name in keys.items()}, len(rows)


def _log_comb(n: int, k: int) -> float:
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def fisher_exact(a: int, b: int, c: int, d: int) -> float:
    """Two-sided Fisher exact p-value of the 2x2 table ``[[a, b], [c, d]]``:
    the total probability, under fixed margins, of tables no more likely
    than the observed one."""
    row, col, n = a + b, a + c, a + b + c + d
    lo, hi = max(0, col - (n - row)), min(row, col)

    def logp(x: int) -> float:
        return _log_comb(col, x) + _log_comb(n - col, row - x) - _log_comb(n, row)

    cut = logp(a) + 1e-9
    return min(1.0, sum(math.exp(lp) for lp in (logp(x) for x in range(lo, hi + 1)) if lp <= cut))


def _score(mask: List[int], labels: List[int], n_pos: int, n_neg: int, threshold: float,
           alpha: float) -> Dict[str, Any]:
    missing = sum(mask)
    out: Dict[str, Any] = {"missing": missing, "blank_rate_1": None, "blank_rate_0": None, "auc": None,
                           "gap": None, "p_value": None, "direction": None, "flagged": False}
    if missing in (0, len(mask)):
        return out
    blank_pos = sum(m for m, y in zip(mask, labels) if y)
    blank_neg = missing - blank_pos
    r1, r0 = blank_pos / n_pos, blank_neg / n_neg
    a = 0.5 + 0.5 * (r1 - r0)  # AUC of a 0/1 score: P(blank | 1) vs P(blank | 0), ties counted half
    gap = abs(blank_pos * n_neg - blank_neg * n_pos) / (2 * n_pos * n_neg)  # |a - 0.5| from integers
    p = fisher_exact(blank_pos, n_pos - blank_pos, blank_neg, n_neg - blank_neg)
    direction = "none" if r1 == r0 else f"blank means label {1 if r1 > r0 else 0}"
    out.update(blank_rate_1=r1, blank_rate_0=r0, auc=a, gap=gap, p_value=p, direction=direction,
               flagged=gap > threshold and p < alpha)
    return out


def missingness_report(data: Any, labels: Iterable[Any], *, threshold: float = DEFAULT_THRESHOLD,
                       alpha: float = DEFAULT_ALPHA) -> Dict[str, Any]:
    """Compare each column's blank rate between the 0/1 label classes.

    ``auc`` is the AUC of the blank indicator, ``0.5 + (blank_rate_1 -
    blank_rate_0) / 2``. A column is flagged when ``|auc - 0.5|`` exceeds
    ``threshold`` and the two-sided Fisher exact p-value of its blank-by-label
    table is below ``alpha`` divided by the number of scored columns
    (Bonferroni), so a gap on few cases or one column among many is not
    flagged by chance. Scored columns whose blanks fall on the same cases form
    a group. Columns never or always blank are listed unscored.

    Returns ``{"cases", "positives", "threshold", "alpha", "alpha_per_field",
    "columns", "groups", "flagged"}``; ``columns`` and ``groups`` are sorted by gap,
    largest first, and ``flagged`` is the sorted names of flagged columns."""
    if isinstance(threshold, bool) or not (isinstance(threshold, (int, float)) and 0 <= threshold < 0.5):
        raise ValueError(f"threshold must be in [0, 0.5), got {threshold!r}")
    if isinstance(alpha, bool) or not (isinstance(alpha, (int, float)) and 0 < alpha <= 1):
        raise ValueError(f"alpha must be in (0, 1], got {alpha!r}")
    masks, n = _masks(data)
    raw = _values(labels, "labels")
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

    scored = sum(1 for mask in masks.values() if 0 < sum(mask) < n)
    per_test = alpha / max(scored, 1)
    columns = [{"column": name, **_score(mask, ys, n_pos, n_neg, threshold, per_test)}
               for name, mask in masks.items()]
    by_mask: Dict[Tuple[int, ...], List[str]] = {}
    for name, mask in masks.items():
        if 0 < sum(mask) < n:
            by_mask.setdefault(tuple(mask), []).append(name)
    groups = [{"columns": sorted(names), **_score(list(mask), ys, n_pos, n_neg, threshold, per_test)}
              for mask, names in by_mask.items() if len(names) > 1]

    def order(item: Dict[str, Any]) -> Tuple[float, str]:
        gap: Optional[float] = item["gap"]
        name = item["column"] if "column" in item else item["columns"][0]
        return (-(gap if gap is not None else -1.0), name)

    columns.sort(key=order)
    groups.sort(key=order)
    return {"cases": n, "positives": n_pos, "threshold": threshold, "alpha": alpha,
            "alpha_per_field": per_test, "columns": columns,
            "groups": groups, "flagged": sorted(c["column"] for c in columns if c["flagged"])}
