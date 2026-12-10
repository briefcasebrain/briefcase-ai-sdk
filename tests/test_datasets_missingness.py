"""Missingness that predicts the label, checked without the native extension."""

import math
import random

import pytest

from briefcase.datasets import missingness as mz


def _frame(n=600, seed=3, leak=True):
    """Synthetic accounts. ``hist_count`` and ``hist_balance`` are history as of a
    cutoff, but come from a later snapshot that leaves a block blank when the
    account had no product of that family then. With ``leak`` the block is
    blank for accounts that opened one after the cutoff (the label); without
    it, blank means no product at the cutoff, independent of the label."""
    r = random.Random(seed)
    rows, labels = [], []
    for _ in range(n):
        y = int(r.random() < 0.3)
        blank = (y == 0 and r.random() < 0.9) if leak else r.random() < 0.5
        rows.append({"age": r.randint(18, 80),
                     "hist_count": None if blank else r.randint(0, 3),
                     "hist_balance": float("nan") if blank else round(r.random() * 1000, 2),
                     "region": "" if r.random() < 0.1 else "north"})
        labels.append(y)
    return rows, labels


def test_a_blank_block_that_encodes_the_label_is_flagged():
    rows, labels = _frame(leak=True)
    report = mz.missingness_report(rows, labels)
    assert report["flagged"] == ["hist_balance", "hist_count"]
    col = {c["column"]: c for c in report["columns"]}["hist_count"]
    assert col["missing"] > 0 and col["auc"] < 0.2 and col["direction"] == "blank means label 0"
    assert [g["columns"] for g in report["groups"]] == [["hist_balance", "hist_count"]]
    assert report["groups"][0]["flagged"]


def test_blanks_independent_of_the_label_pass():
    rows, labels = _frame(leak=False)
    report = mz.missingness_report(rows, labels)
    assert report["flagged"] == []
    assert [g["columns"] for g in report["groups"]] == [["hist_balance", "hist_count"]]
    assert not report["groups"][0]["flagged"]


def test_none_nan_empty_string_and_absent_keys_count_as_missing():
    assert [mz.is_missing(v) for v in (None, math.nan, "", "  ", 0, 0.0, "0", False)] == [
        True, True, True, True, False, False, False, False]
    report = mz.missingness_report([{"a": 1}, {}, {"a": 2}, {}], [1, 0, 1, 0])
    assert {c["column"]: c["missing"] for c in report["columns"]} == {"a": 2}


def test_columns_mapping_is_read_like_records():
    rows, labels = _frame(leak=True)
    columns = {k: [row[k] for row in rows] for k in rows[0]}
    assert mz.missingness_report(columns, labels)["flagged"] == ["hist_balance", "hist_count"]


def test_a_column_never_or_always_blank_is_not_scored():
    report = mz.missingness_report([{"a": 1, "b": None}, {"a": 2, "b": None}], [0, 1])
    assert {c["column"]: c["auc"] for c in report["columns"]} == {"a": None, "b": None}
    assert report["flagged"] == []


def test_a_small_gap_on_few_cases_is_within_noise():
    rows = [{"a": None if i % 4 == 0 else 1} for i in range(40)]
    labels = [int(i % 4 == 0 and i < 20) if i % 4 == 0 else i % 2 for i in range(40)]
    col = mz.missingness_report(rows, labels)["columns"][0]
    assert abs(col["auc"] - 0.5) > 0.05 and not col["flagged"]


@pytest.mark.parametrize("labels, message", [([0, 2], "0 or 1"), ([1, 1], "both classes"),
                                             ([0, 1, 1], "3 labels for 2 rows")])
def test_labels_must_be_two_class_and_line_up(labels, message):
    with pytest.raises(ValueError, match=message):
        mz.missingness_report([{"a": 1}, {"a": None}], labels)


def test_threshold_must_be_in_range():
    with pytest.raises(ValueError, match="threshold"):
        mz.missingness_report([{"a": 1}, {"a": None}], [0, 1], threshold=0.6)
