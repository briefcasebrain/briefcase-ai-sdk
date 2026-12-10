"""Missingness that predicts the label, checked without the native extension."""

import math
import random

import pytest

from briefcase.datasets import missingness as mz


def _frame(n=600, seed=3, leak=True):
    """Synthetic accounts. ``hist_count`` and ``hist_balance`` are history as of a
    cutoff, but come from a later snapshot that leaves a block blank when the
    account held no product of that family at snapshot time. With ``leak`` the
    block is blank for most accounts that did not open one after the cutoff
    (label 0), since an account that opened one has a block; without it, the
    blanks are independent of the label."""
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
    assert col["blank_rate_0"] > 0.8 and col["blank_rate_1"] == 0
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


def test_a_large_gap_on_few_cases_is_within_noise():
    rows = [{"a": 1}] * 4 + [{"a": None}] * 3 + [{"a": 1}]
    col = mz.missingness_report(rows, [1, 1, 1, 1, 0, 0, 0, 0])["columns"][0]
    assert col["gap"] == 0.375 and col["p_value"] > 0.1 and not col["flagged"]


def test_a_blank_on_the_rare_class_is_flagged():
    rows = [{"a": None}] * 5 + [{"a": 1}] * 215
    col = mz.missingness_report(rows, [1] * 20 + [0] * 200)["columns"][0]
    assert col["auc"] == 0.625 and col["p_value"] < 1e-5 and col["flagged"]
    assert col["direction"] == "blank means label 1"


def test_a_tiny_gap_on_many_cases_is_below_the_threshold():
    rows = [{"a": None}] * 2200 + [{"a": 1}] * 1800 + [{"a": None}] * 2000 + [{"a": 1}] * 2000
    col = mz.missingness_report(rows, [1] * 4000 + [0] * 4000)["columns"][0]
    assert col["gap"] == pytest.approx(0.025) and col["p_value"] < 0.001 and not col["flagged"]


def test_the_significance_level_is_shared_across_fields():
    # f0 is blank on 10 of 40 positives and no negatives: Fisher p 0.00103, flagged alone or with a
    # divisor up to 9, not with the 20 fields scored here (three distinct blank patterns among them)
    labels = [int(i < 40) for i in range(80)]
    rows = [{"f0": None if i < 10 else 1, **{f"f{k}": None if (i + k) % 2 else 1 for k in range(1, 20)}}
            for i in range(80)]
    one = mz.missingness_report([{"f0": r["f0"]} for r in rows], labels)["columns"][0]
    many = {c["column"]: c for c in mz.missingness_report(rows, labels)["columns"]}["f0"]
    assert one["p_value"] == many["p_value"] and 0.01 / 20 <= one["p_value"] < 0.01 / 9
    assert mz.missingness_report(rows, labels)["alpha_per_field"] == 0.01 / 20
    assert one["flagged"] and not many["flagged"]


class NAType:
    """Behaves like pandas.NA: comparisons return itself and truth testing raises."""

    def __eq__(self, other):
        return self

    __ne__ = __eq__

    def __bool__(self):
        raise TypeError("boolean value of NA is ambiguous")

    __hash__ = object.__hash__


def test_an_na_scalar_whose_truth_is_ambiguous_counts_as_missing():
    na = NAType()
    labels = [i % 2 for i in range(40)]
    assert mz.is_missing(na)
    assert mz.missingness_report({"hist": [na if y == 0 else 1 for y in labels]}, labels)["flagged"] == ["hist"]


def test_pandas_na_and_dataframes_are_read():
    pd = pytest.importorskip("pandas")
    assert mz.is_missing(pd.NA) and mz.is_missing(pd.NaT)
    labels = [i % 2 for i in range(200)]
    frame = pd.DataFrame({"hist": pd.array([None if y == 0 else 1 for y in labels], dtype="Int64"),
                          "age": [30] * 200})
    report = mz.missingness_report(frame, labels)
    assert report["flagged"] == ["hist"]


def test_odd_keys_and_equal_rates_are_reported():
    assert mz.missingness_report([{"": None}, {"": 1}] * 10, [0, 1] * 10)["flagged"] == [""]
    keyed = mz.missingness_report([{1: 0}, {1: None}, {1: 0}, {1: None}], [0, 1, 0, 1])["columns"][0]
    assert keyed["column"] == "1" and keyed["missing"] == 2
    even = mz.missingness_report([{"a": None}, {"a": 1}, {"a": None}, {"a": 1}], [1, 1, 0, 0])["columns"][0]
    assert even["auc"] == 0.5 and even["direction"] == "none"


@pytest.mark.parametrize("labels, message", [([0, 2], "0 or 1"), ([1, 1], "both classes"),
                                             ([0, 1, 1], "3 labels for 2 rows")])
def test_labels_must_be_two_class_and_line_up(labels, message):
    with pytest.raises(ValueError, match=message):
        mz.missingness_report([{"a": 1}, {"a": None}], labels)


def test_threshold_must_be_in_range():
    with pytest.raises(ValueError, match="threshold"):
        mz.missingness_report([{"a": 1}, {"a": None}], [0, 1], threshold=0.6)


@pytest.mark.parametrize("alpha", [0, -0.1, 1.5])
def test_alpha_must_be_in_range(alpha):
    with pytest.raises(ValueError, match="alpha"):
        mz.missingness_report([{"a": 1}, {"a": None}], [0, 1], alpha=alpha)


def test_alpha_of_one_is_accepted():
    assert mz.missingness_report([{"a": 1}, {"a": None}], [0, 1], alpha=1)["alpha"] == 1


def test_keys_that_read_the_same_are_refused():
    with pytest.raises(ValueError, match="both named '1'"):
        mz.missingness_report([{1: None, "1": 1}, {1: 0, "1": 1}], [1, 0])
    with pytest.raises(ValueError, match="both named '1'"):
        mz.missingness_report({1: [None, 0], "1": [1, 1]}, [1, 0])


@pytest.mark.parametrize("fields, flagged", [(20, False), (19, True)])
def test_a_field_is_compared_with_alpha_over_the_number_of_fields_scored(fields, flagged):
    # f0 is blank on 10 of 22 positives and no negatives: Fisher p 0.000521, between 0.01/20 and 0.01/19
    labels = [int(i < 22) for i in range(44)]
    rows = [{"f0": None if i < 10 else 1, **{f"f{k}": None if (i + k) % 2 else 1 for k in range(1, fields)}}
            for i in range(44)]
    f0 = {c["column"]: c for c in mz.missingness_report(rows, labels)["columns"]}["f0"]
    assert 0.01 / 20 < f0["p_value"] < 0.01 / 19 and f0["flagged"] is flagged
