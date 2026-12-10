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
    report = mz.missingness_report([{"a": 1}, {"a": None}], [0, 1], alpha=1)
    assert report["alpha"] == 1
    assert report["columns"][0]["p_value"] == 1.0 and report["flagged"] == []  # p must be below alpha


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


def test_an_unscored_field_does_not_count_toward_the_alpha_split():
    # 19 scored fields and one never blank: alpha is split 19 ways, so f0 (p 0.000521) is flagged
    labels = [int(i < 22) for i in range(44)]
    rows = [{"age": 30, "gone": None, "f0": None if i < 10 else 1,
             **{f"f{k}": None if (i + k) % 2 else 1 for k in range(1, 19)}} for i in range(44)]
    report = mz.missingness_report(rows, labels)
    assert report["alpha_per_field"] == 0.01 / 19 and "f0" in report["flagged"]


def test_fields_never_or_always_blank_form_no_group():
    report = mz.missingness_report([{"a": 1, "b": 2, "c": None, "d": None}, {"a": 3, "b": 4, "c": None, "d": None}],
                                   [0, 1])
    assert report["groups"] == []


def test_the_p_value_is_two_sided_fisher_not_twice_one_tail():
    # unequal classes: exact two-sided p 0.00124, twice the one-sided tail 0.00247
    report = mz.missingness_report([{"a": None}] * 4 + [{"a": 1}] * 96, [1] * 20 + [0] * 80, alpha=0.002)
    (col,) = report["columns"]
    assert 0.0012 < col["p_value"] < 0.0013 and report["flagged"] == ["a"]


def test_the_threshold_boundary_reads_the_same_for_either_label():
    rows = [{"a": None}] * 10 + [{"a": 1}] * 190
    ones_first = mz.missingness_report(rows, [1] * 100 + [0] * 100)
    zeros_first = mz.missingness_report(rows, [0] * 100 + [1] * 100)
    assert ones_first["columns"][0]["gap"] == zeros_first["columns"][0]["gap"] == 0.05
    assert ones_first["flagged"] == zeros_first["flagged"] == []


@pytest.mark.parametrize("data", [{"hist": {0: None, 1: 1}}, {"a": "x "}, {"a": 1}, {"a": {None, 1}}])
def test_a_column_that_is_not_a_list_is_refused(data):
    with pytest.raises(ValueError, match="not a list of values"):
        mz.missingness_report(data, [0, 1])


def test_columns_of_different_lengths_are_refused():
    with pytest.raises(ValueError, match="different lengths"):
        mz.missingness_report({"a": [1, 2], "b": [1]}, [0, 1])


@pytest.mark.parametrize("kwargs", [{"threshold": -0.1}, {"threshold": 0.5}, {"threshold": False}, {"alpha": True}])
def test_bounds_and_booleans_are_refused(kwargs):
    with pytest.raises(ValueError):
        mz.missingness_report([{"a": 1}, {"a": None}], [0, 1], **kwargs)


def test_true_and_one_are_separate_record_keys():
    with pytest.raises(ValueError, match="both named '1'"):
        mz.missingness_report([{True: None}, {"1": 1}, {1: None}, {True: 1}], [1, 0, 1, 0])


def test_decimal_and_numpy_style_nans_are_blank():
    from decimal import Decimal
    assert mz.is_missing(Decimal("NaN")) is True and mz.is_missing(Decimal("1")) is False
    assert mz.is_missing(Decimal("sNaN")) is True


def test_columns_are_sorted_by_gap():
    # gap order (z 0.5, a 0.25, b 0.0, then unscored aa) differs from both row order and name order
    rows = ([{"aa": 1, "b": None, "a": None, "z": None}] * 10 + [{"aa": 1, "b": 1, "a": 1, "z": None}] * 10
            + [{"aa": 1, "b": None, "a": 1, "z": 1}] * 10 + [{"aa": 1, "b": 1, "a": 1, "z": 1}] * 10)
    report = mz.missingness_report(rows, [1] * 20 + [0] * 20)
    assert [c["column"] for c in report["columns"]] == ["z", "a", "b", "aa"]


def test_groups_are_sorted_by_gap():
    rows = ([{"a1": None, "a2": None, "z1": None, "z2": None}] * 10 + [{"a1": 1, "a2": 1, "z1": None, "z2": None}] * 10
            + [{"a1": 1, "a2": 1, "z1": 1, "z2": 1}] * 20)
    report = mz.missingness_report(rows, [1] * 20 + [0] * 20)
    assert [g["columns"] for g in report["groups"]] == [["z1", "z2"], ["a1", "a2"]]


def test_true_and_one_are_read_as_separate_keys():
    # each key is absent on every case of one class
    report = mz.missingness_report([{True: "a"}, {1: "b"}] * 10, [1, 0] * 10)
    assert report["flagged"] == ["1", "True"]


class _Frame:  # a column mapping with rows but no columns, like an empty DataFrame
    shape = (4, 0)

    def items(self):
        return iter(())


def test_a_frame_with_no_columns_keeps_its_row_count():
    report = mz.missingness_report(_Frame(), [0, 1, 0, 1])
    assert report["cases"] == 4 and report["columns"] == []


class _Grid:
    ndim = 2

    def __iter__(self):
        return iter([[None, 1], [None, 1]])


class _NoIter:
    __iter__ = None


@pytest.mark.parametrize("value", [bytearray(b"ab"), memoryview(b"ab"), _Grid(), _NoIter()])
def test_buffers_grids_and_non_iterables_are_not_columns(value):
    with pytest.raises(ValueError, match="not a list of values"):
        mz.missingness_report({"a": value}, [0, 1])


class _NanLike:  # unequal to itself, like a NaN scalar from another library
    def __eq__(self, other):
        return False

    def __ne__(self, other):
        return True


class _Proxy:  # answers every attribute with a callable
    def __getattr__(self, name):
        return lambda *a: True


def test_values_unequal_to_themselves_are_blank_and_other_objects_are_not():
    assert mz.is_missing(_NanLike()) is True
    assert mz.is_missing(complex("nan")) is True
    assert mz.is_missing(_Proxy()) is False


def test_an_error_while_reading_a_column_is_not_reported_as_a_bad_column():
    with pytest.raises(TypeError):
        mz.missingness_report({"a": map(int, [None, 1])}, [0, 1])


class _Table:  # 2-D, with shape but no ndim
    shape = (2, 2)

    def __iter__(self):
        return iter(["x", "y"])


def test_a_table_without_ndim_is_not_a_column():
    with pytest.raises(ValueError, match="not a list of values"):
        mz.missingness_report({"a": _Table()}, [0, 1])


def test_tuple_keys_with_true_and_one_stay_separate():
    report = mz.missingness_report([{(True,): "a"}, {(1,): "b"}] * 10, [1, 0] * 10)
    assert report["flagged"] == ["(1,)", "(True,)"]


def test_equal_gaps_are_ordered_by_name():
    report = mz.missingness_report([{"b": None, "a": None}] * 10 + [{"b": 1, "a": 1}] * 10, [1] * 10 + [0] * 10)
    assert [c["column"] for c in report["columns"]] == ["a", "b"]


def test_keys_equal_in_name_and_value_are_one_column_whatever_their_type():
    from decimal import Decimal

    class Field(str):
        pass

    for rows, missing in (([{Field("a"): 1}, {"a": None}], 1), ([{Field("a"): None}, {"a": 1}], 1),
                          ([{Field("a"): 1}, {"a": 2}], 0), ([{Decimal("1"): None}, {1: 2}], 1)):
        columns = mz.missingness_report(rows, [0, 1])["columns"]
        assert [c["missing"] for c in columns] == [missing]


@pytest.mark.parametrize("labels", [{0: 1, 1: 0}, {0, 1}, b"\x01\x00", bytearray(b"\x01\x00"), "10"])
def test_labels_that_are_not_a_list_of_values_are_refused(labels):
    with pytest.raises(ValueError, match="labels is a"):
        mz.missingness_report({"a": [None, 1]}, labels)


def test_a_two_dimensional_table_of_labels_is_refused():
    class _Table:
        shape = (2, 2)

        def __iter__(self):
            return iter([0, 1])

    with pytest.raises(ValueError, match="labels is a _Table"):
        mz.missingness_report({"a": [None, 1]}, _Table())


def test_a_masked_value_is_blank_and_an_array_in_a_cell_is_not():
    class MaskedConstant:  # stands in for numpy.ma.masked, whose != is masked and so falsy
        def __ne__(self, other):
            return self

        def __bool__(self):
            return False

    class _Cell:  # a one-element array holding NaN
        ndim = 1

        def __ne__(self, other):
            return True

    assert mz.is_missing(MaskedConstant())
    assert not mz.is_missing(_Cell())


def test_a_value_whose_comparison_cannot_be_read_as_true_or_false_is_not_blank():
    class _Ambiguous:
        def __ne__(self, other):
            return self

        def __bool__(self):
            raise ValueError("ambiguous")

    assert mz.is_missing(_Ambiguous()) is False


def test_records_in_an_object_with_an_items_attribute_are_read_as_records():
    class Batch:
        def __init__(self, items):
            self.items = items

        def __iter__(self):
            return iter(self.items)

    assert mz.missingness_report(Batch([{"a": None}, {"a": 1}]), [1, 0])["cases"] == 2


def test_a_one_dimensional_shape_only_column_is_read():
    class _Series:
        shape = (2,)

        def __iter__(self):
            return iter([None, 1])

    assert mz.missingness_report({"a": _Series()}, [1, 0])["columns"][0]["missing"] == 1


def test_groups_with_equal_gaps_are_ordered_by_first_name():
    rows = [{"b1": None, "b2": None, "a1": 1, "a2": 1}] * 10 + [{"b1": 1, "b2": 1, "a1": None, "a2": None}] * 10
    report = mz.missingness_report(rows, [1] * 10 + [0] * 10)
    assert [g["columns"] for g in report["groups"]] == [["a1", "a2"], ["b1", "b2"]]


def test_flagged_names_are_sorted_even_when_gaps_differ():
    rows = [{"z": None, "a": None}] * 10 + [{"z": None, "a": 1}] * 10 + [{"z": 1, "a": 1}] * 20
    report = mz.missingness_report(rows, [1] * 20 + [0] * 20)
    assert [c["column"] for c in report["columns"]][:2] == ["z", "a"]
    assert report["flagged"] == ["a", "z"]


def test_arrays_and_collections_in_a_cell_are_values_and_odd_scalars_are_still_read():
    import array

    class _Expr:  # every attribute is itself, and its truth cannot be read
        def __getattr__(self, name):
            return self

        def __ne__(self, other):
            return self

        def __bool__(self):
            raise ValueError("ambiguous")

    class _ScalarNan:
        ndim = None

        def __ne__(self, other):
            return True

    class _ShapeCell:
        shape = (1,)

        def __ne__(self, other):
            return True

    assert mz.is_missing(_Expr()) is False
    assert mz.is_missing(_ScalarNan()) is True
    assert mz.is_missing(_ShapeCell()) is False
    assert mz.is_missing(array.array("d", [float("nan")])) is False


@pytest.mark.parametrize("error", [TypeError, ArithmeticError])
def test_a_comparison_that_raises_is_not_blank(error):
    class _Raises:
        def __ne__(self, other):
            raise error("cannot compare")

    assert mz.is_missing(_Raises()) is False


def test_column_shapes_that_are_not_one_dimensional_tuples_are_handled():
    class _IntShape:
        shape = 2

        def __iter__(self):
            return iter([None, 1])

    class _ZeroD:
        ndim = 0

        def __iter__(self):
            return iter([None, 1])

    assert mz.missingness_report({"a": _IntShape()}, [1, 0])["columns"][0]["missing"] == 1
    with pytest.raises(ValueError, match="not a list of values"):
        mz.missingness_report({"a": _ZeroD()}, [1, 0])


def test_a_list_of_records_with_an_items_method_is_read_as_records():
    class _Rows(list):
        def items(self):
            return [("x", [None, 1])]

    assert [c["column"] for c in mz.missingness_report(_Rows([{"a": None}, {"a": 1}]), [1, 0])["columns"]] == ["a"]


def test_a_row_that_is_not_a_mapping_is_refused():
    with pytest.raises(ValueError, match="row 0 is a list"):
        mz.missingness_report([[1], [None]], [0, 1])


def test_a_threshold_of_zero_is_accepted():
    assert mz.missingness_report([{"a": 1}, {"a": None}], [0, 1], threshold=0)["threshold"] == 0
