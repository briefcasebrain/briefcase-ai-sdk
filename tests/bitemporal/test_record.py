"""Tests for BitemporalRecord."""

from datetime import datetime, timezone, timedelta

import pytest

from briefcase.bitemporal import BitemporalRecord


UTC = timezone.utc


def _ts(seconds: int = 0) -> datetime:
    return datetime(2026, 4, 17, 12, 0, 0, tzinfo=UTC) + timedelta(seconds=seconds)


def test_new_assigns_defaults():
    r = BitemporalRecord.new(
        key="USDC/USD", valid_time=_ts(), value=1.0001, source="bloomberg"
    )
    assert r.key == "USDC/USD"
    assert r.value == 1.0001
    assert r.source == "bloomberg"
    assert r.transaction_time.tzinfo is UTC
    assert r.record_id  # uuid assigned
    assert r.parent_record_id is None


def test_valid_time_must_be_tzaware():
    naive = datetime(2026, 4, 17, 12, 0, 0)
    with pytest.raises(ValueError):
        BitemporalRecord.new(key="k", valid_time=naive, value=1, source="s")


def test_transaction_time_must_be_tzaware_when_supplied():
    naive = datetime(2026, 4, 17, 12, 0, 0)
    with pytest.raises(ValueError):
        BitemporalRecord.new(
            key="k", valid_time=_ts(), value=1, source="s", transaction_time=naive
        )


def test_content_hash_stable_across_construction():
    r1 = BitemporalRecord.new(
        key="k", valid_time=_ts(), value={"a": 1, "b": 2}, source="s",
    )
    r2 = BitemporalRecord.new(
        key="k", valid_time=_ts(), value={"b": 2, "a": 1}, source="s",
    )
    # Different UUIDs, same content hash.
    assert r1.record_id != r2.record_id
    assert r1.content_hash() == r2.content_hash()


def test_roundtrip_to_dict_from_dict():
    r = BitemporalRecord.new(
        key="k",
        valid_time=_ts(),
        value={"x": 1},
        source="s",
        decision="dec-123",
        source_trust_level="primary",
        metadata={"feed": "v2"},
    )
    again = BitemporalRecord.from_dict(r.to_dict())
    assert again == r


def test_record_is_frozen():
    r = BitemporalRecord.new(key="k", valid_time=_ts(), value=1, source="s")
    with pytest.raises(Exception):
        r.value = 2  # type: ignore[misc]


def test_content_hash_of_mixed_type_keys_ignores_insertion_order():
    when = datetime(2026, 4, 17, tzinfo=timezone.utc)
    a = BitemporalRecord.new(key="k", valid_time=when, value={1: "a", "b": 2}, source="s")
    b = BitemporalRecord.new(key="k", valid_time=when, value={"b": 2, 1: "a"}, source="s")
    assert a.content_hash() == b.content_hash()


def test_dumps_sorted_matches_json_dumps_for_sortable_keys():
    import json

    from briefcase.integrity.canonical import dumps_sorted

    nan = float("nan")
    for value in (
        {"b": 1, "a": [1, {"z": 0, "y": 1.5}]},
        {2: "x", 10: "y"},
        [None, True, object.__new__(object)],
        {nan: 1, float("nan"): 2, 0: 3},
    ):
        assert dumps_sorted(value) == json.dumps(value, sort_keys=True, default=str)


def test_dumps_sorted_rekeys_only_dicts_that_cannot_be_sorted():
    from briefcase.integrity.canonical import dumps_sorted

    value = {"m": {1: 0, "x": 1, None: 2}, "n": {2: 0, 10: 0}}
    assert dumps_sorted(value) == '{"m": {"1": 0, "null": 2, "x": 1}, "n": {"2": 0, "10": 0}}'
    with pytest.raises(ValueError, match="collide"):
        dumps_sorted({1: "a", "1": "b"})
    with pytest.raises(ValueError, match="collide"):
        dumps_sorted({1: 0, "\U0001F600": 1, "\ud83d\ude00": 2})
    deep: object = {1: 0, "x": 1}
    for _ in range(600):
        deep = [deep]
    assert dumps_sorted(deep).count("[") == 600
    loop = {1: 0, "x": None}
    loop["x"] = loop
    with pytest.raises(ValueError, match="Circular"):
        dumps_sorted(loop)
