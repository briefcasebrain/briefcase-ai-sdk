"""SqliteBitemporalBackend — durable reference backend."""

from __future__ import annotations

import os
import tempfile
from datetime import datetime, timedelta, timezone

import pytest

from briefcase.bitemporal import (
    AsOfView,
    BitemporalRecord,
    BitemporalStore,
    append_correction,
)
from briefcase.bitemporal.backends import SqliteBitemporalBackend


UTC = timezone.utc


def _record(key: str = "k", px: float = 1.0) -> BitemporalRecord:
    return BitemporalRecord.new(
        key=key,
        valid_time=datetime(2026, 4, 17, tzinfo=UTC),
        value={"px": px},
        source="test",
        source_trust_level="primary",
    )


def test_memory_backend_round_trip():
    store = SqliteBitemporalBackend(":memory:", wal=False)
    r = _record()
    store.append(r)
    assert store.latest("k").record_id == r.record_id
    assert store.latest("k").value == {"px": 1.0}
    assert store.keys() == ["k"]
    assert len(store) == 1


def test_file_backend_survives_reopen():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "bt.db")
        with SqliteBitemporalBackend(path) as a:
            a.append(_record())
        with SqliteBitemporalBackend(path) as b:
            assert b.latest("k") is not None
            assert len(b) == 1


def test_satisfies_bitemporal_store_protocol():
    store = SqliteBitemporalBackend(":memory:", wal=False)
    assert isinstance(store, BitemporalStore)


def test_append_only_trigger_blocks_update():
    store = SqliteBitemporalBackend(":memory:", wal=False)
    store.append(_record())
    with pytest.raises(Exception, match="append-only"):
        store._conn.execute(
            "UPDATE bitemporal_records SET source='tamper' WHERE key='k'"
        )


def test_append_only_trigger_blocks_delete():
    store = SqliteBitemporalBackend(":memory:", wal=False)
    store.append(_record())
    with pytest.raises(Exception, match="append-only"):
        store._conn.execute("DELETE FROM bitemporal_records WHERE key='k'")


def test_duplicate_record_id_rejected():
    store = SqliteBitemporalBackend(":memory:", wal=False)
    r = _record()
    store.append(r)
    with pytest.raises(ValueError):
        store.append(r)


def test_as_of_filters_transaction_time():
    store = SqliteBitemporalBackend(":memory:", wal=False)
    r1 = BitemporalRecord.new(
        key="k",
        valid_time=datetime(2026, 4, 17, tzinfo=UTC),
        value={"px": 1.0001},
        source="test",
        transaction_time=datetime(2026, 4, 17, tzinfo=UTC),
    )
    store.append(r1)
    correction = append_correction(
        store, r1,
        corrected_value={"px": 1.0002},
        transaction_time=datetime(2026, 5, 17, tzinfo=UTC),
    )

    # Live view — correction wins.
    assert store.latest("k").value == {"px": 1.0002}

    # Clamp to a day before the correction landed.
    early = store.as_of("k", transaction_time=datetime(2026, 5, 1, tzinfo=UTC))
    assert early.value == {"px": 1.0001}
    assert early.record_id == r1.record_id

    # Clamp to a day after — correction is visible.
    late = store.as_of("k", transaction_time=datetime(2026, 6, 1, tzinfo=UTC))
    assert late.record_id == correction.record_id


def test_as_of_orders_mixed_offset_timestamps_chronologically():
    """TEXT comparison of stored timestamps must equal chronological order
    even when records carry different UTC offsets."""
    store = SqliteBitemporalBackend(":memory:", wal=False)
    ist = timezone(timedelta(hours=5, minutes=30))
    earlier = BitemporalRecord.new(
        key="k",
        valid_time=datetime(2026, 1, 1, tzinfo=UTC),
        value={"px": 1.0},
        source="test",
        # 10:00+05:30 is 04:30 UTC
        transaction_time=datetime(2026, 1, 1, 10, 0, tzinfo=ist),
    )
    later = BitemporalRecord.new(
        key="k",
        valid_time=datetime(2026, 1, 1, tzinfo=UTC),
        value={"px": 2.0},
        source="test",
        transaction_time=datetime(2026, 1, 1, 5, 0, tzinfo=UTC),
    )
    store.append_many([earlier, later])

    # Live view: the 05:00 UTC record is the latest belief.
    assert store.latest("k").value == {"px": 2.0}

    # Clamp between the two instants: only the 04:30 UTC record is visible.
    mid = store.as_of(
        "k", transaction_time=datetime(2026, 1, 1, 4, 45, tzinfo=UTC)
    )
    assert mid is not None
    assert mid.value == {"px": 1.0}

    # History is chronological, not lexicographic.
    hist = store.history("k")
    assert [r.value["px"] for r in hist] == [1.0, 2.0]


def test_asof_view_wraps_sqlite_backend():
    store = SqliteBitemporalBackend(":memory:", wal=False)
    r1 = _record(px=1.0)
    store.append(r1)
    with AsOfView(store, transaction_time=datetime(2030, 1, 1, tzinfo=UTC)) as view:
        assert view.latest("k").record_id == r1.record_id


def test_open_normalizes_legacy_timestamp_rows(tmp_path):
    """Rows written by earlier versions with non-UTC offsets are rewritten to
    the normalized UTC form on open, so as_of TEXT comparisons stay correct."""
    import sqlite3

    db = str(tmp_path / "bt.db")
    SqliteBitemporalBackend(db, wal=False).close()

    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO bitemporal_records "
        "(record_id, key, valid_time, transaction_time, value_json, content_hash) "
        "VALUES ('r1', 'k', '2026-01-01T10:00:00+05:30', "
        "'2026-01-01T10:00:00+05:30', '{\"px\": 1.0}', 'h')"
    )
    conn.commit()
    conn.close()

    store = SqliteBitemporalBackend(db, wal=False)

    # 10:00+05:30 is 04:30 UTC, so it is visible as of 05:00 UTC.
    rec = store.as_of("k", transaction_time=datetime(2026, 1, 1, 5, 0, tzinfo=UTC))
    assert rec is not None
    assert rec.record_id == "r1"

    # The stored string is now the normalized form.
    row = store._conn.execute(
        "SELECT transaction_time FROM bitemporal_records WHERE record_id = 'r1'"
    ).fetchone()
    assert row["transaction_time"] == "2026-01-01T04:30:00+00:00"

    # The append-only triggers are back in force after the rewrite.
    with pytest.raises(Exception, match="append-only"):
        store._conn.execute("UPDATE bitemporal_records SET key = 'x'")
    store.close()


def _seed_legacy_offsets(db):
    """Two rows whose stored offsets order the opposite way as text."""
    import sqlite3

    conn = sqlite3.connect(db)
    conn.executemany(
        "INSERT INTO bitemporal_records "
        "(record_id, key, valid_time, transaction_time, value_json, content_hash) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            # 10:00+05:30 is 04:30 UTC (earlier).
            ("early", "k", "2026-01-01T10:00:00+05:30", "2026-01-01T10:00:00+05:30",
             '{"px": 1.0}', "h1"),
            # 06:00+00:00 is 06:00 UTC (later), but sorts *before* as raw text.
            ("late", "k", "2026-01-01T06:00:00+00:00", "2026-01-01T06:00:00+00:00",
             '{"px": 2.0}', "h2"),
        ],
    )
    conn.commit()
    conn.close()


def test_read_only_store_answers_as_of_correctly(tmp_path):
    """A read-only store cannot rewrite legacy offsets, so the comparison must
    normalize at query time. Raw TEXT ordering puts 06:00+00:00 before
    10:00+05:30 even though it is 90 minutes later in real time."""
    import os

    db = str(tmp_path / "ro_correct.db")
    SqliteBitemporalBackend(db, wal=False).close()
    _seed_legacy_offsets(db)
    os.chmod(db, 0o444)

    try:
        store = SqliteBitemporalBackend(db, wal=False)
        # As of 05:00 UTC only the 04:30 UTC row exists.
        rec = store.as_of("k", transaction_time=datetime(2026, 1, 1, 5, 0, tzinfo=UTC))
        assert rec is not None and rec.record_id == "early"

        # As of 07:00 UTC both exist; the latest is the 06:00 UTC row.
        rec = store.as_of("k", transaction_time=datetime(2026, 1, 1, 7, 0, tzinfo=UTC))
        assert rec is not None and rec.record_id == "late"
        store.close()
    finally:
        os.chmod(db, 0o644)


def test_writable_store_still_normalizes_on_open(tmp_path):
    """The rewrite stays the fast path: a writable store stores normalized
    text, so queries keep comparing an indexable column directly."""
    db = str(tmp_path / "rw.db")
    SqliteBitemporalBackend(db, wal=False).close()
    _seed_legacy_offsets(db)

    store = SqliteBitemporalBackend(db, wal=False)
    rows = store._conn.execute(
        "SELECT transaction_time FROM bitemporal_records ORDER BY record_id"
    ).fetchall()
    assert [r["transaction_time"] for r in rows] == [
        "2026-01-01T04:30:00+00:00",
        "2026-01-01T06:00:00+00:00",
    ]
    rec = store.as_of("k", transaction_time=datetime(2026, 1, 1, 7, 0, tzinfo=UTC))
    assert rec is not None and rec.record_id == "late"
    store.close()


def test_read_only_store_opens_for_queries(tmp_path):
    """An archived or read-only-mounted audit database must still open. The
    legacy-timestamp rewrite is a repair, not a precondition for reading."""
    import os
    import sqlite3

    db = str(tmp_path / "ro.db")
    SqliteBitemporalBackend(db, wal=False).close()

    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO bitemporal_records "
        "(record_id, key, valid_time, transaction_time, value_json, content_hash) "
        "VALUES ('r1', 'k', '2026-01-01T10:00:00+05:30', "
        "'2026-01-01T10:00:00+05:30', '{\"px\": 1.0}', 'h')"
    )
    conn.commit()
    conn.close()
    os.chmod(db, 0o444)

    try:
        store = SqliteBitemporalBackend(db, wal=False)
        assert store.as_of("k", transaction_time=datetime(2026, 1, 1, 23, 0, tzinfo=UTC)) is not None
        store.close()
    finally:
        os.chmod(db, 0o644)


def test_as_of_accepts_a_cutoff_past_the_last_utc_datetime():
    minus_five = timezone(timedelta(hours=-5))
    with SqliteBitemporalBackend(":memory:", wal=False) as store:
        store.append(_record(px=1.0))
        seen = store.as_of("k", transaction_time=datetime.max.replace(tzinfo=minus_five),
                           valid_time=datetime.max.replace(tzinfo=minus_five))
        assert seen is not None and seen.value == {"px": 1.0}


def test_as_of_cutoff_before_the_first_utc_datetime_sees_nothing():
    plus_five = timezone(timedelta(hours=5))
    with SqliteBitemporalBackend(":memory:", wal=False) as store:
        store.append(BitemporalRecord.new(key="k", valid_time=datetime.min.replace(tzinfo=UTC),
                                          value=1, source="s",
                                          transaction_time=datetime.min.replace(tzinfo=UTC)))
        assert store.as_of("k", transaction_time=datetime.min.replace(tzinfo=plus_five)) is None


def test_append_refuses_a_time_outside_the_utc_range_with_value_error():
    minus_five = timezone(timedelta(hours=-5))
    far = datetime.max.replace(tzinfo=minus_five)
    with SqliteBitemporalBackend(":memory:", wal=False) as store:
        with pytest.raises(ValueError, match="UTC"):
            store.append(BitemporalRecord.new(key="k", valid_time=far, value=1,
                                              source="s", transaction_time=far))
        assert len(store) == 0


def test_read_only_store_accepts_a_cutoff_past_the_last_utc_datetime(tmp_path):
    """The UTC-normalizing comparison must not turn an out-of-range bound into NULL."""
    import os

    db = str(tmp_path / "ro_max.db")
    SqliteBitemporalBackend(db, wal=False).close()
    _seed_legacy_offsets(db)
    os.chmod(db, 0o444)
    try:
        store = SqliteBitemporalBackend(db, wal=False)
        far = datetime.max.replace(tzinfo=timezone(timedelta(hours=-5)))
        rec = store.as_of("k", transaction_time=far, valid_time=far)
        assert rec is not None and rec.record_id == "late"
        store.close()
    finally:
        os.chmod(db, 0o644)


def test_read_only_store_compares_below_a_millisecond(tmp_path):
    """Legacy rows on a read-only store compare at full microsecond precision."""
    import sqlite3

    db = str(tmp_path / "ro_micro.db")
    SqliteBitemporalBackend(db, wal=False).close()
    conn = sqlite3.connect(db)
    conn.executemany(
        "INSERT INTO bitemporal_records "
        "(record_id, key, valid_time, transaction_time, value_json, content_hash) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("first", "k", "2026-01-01T10:00:00.000100+05:30",
             "2026-01-01T10:00:00.000100+05:30", '{"px": 1.0}', "h1"),
            ("second", "k", "2026-01-01T10:00:00.000600+05:30",
             "2026-01-01T10:00:00.000600+05:30", '{"px": 2.0}', "h2"),
        ],
    )
    conn.commit()
    conn.close()
    _make_read_only(db)
    try:
        with SqliteBitemporalBackend(db, wal=False) as store:
            assert store._compare_in_utc
            at = datetime(2026, 1, 1, 4, 30, tzinfo=UTC)
            assert store.as_of("k", transaction_time=at + timedelta(microseconds=50)) is None
            rec = store.as_of("k", transaction_time=at + timedelta(microseconds=300))
            assert rec is not None and rec.record_id == "first"
            assert store.latest("k").record_id == "second"
            assert [r.record_id for r in store.history("k")] == ["first", "second"]
    finally:
        os.chmod(db, 0o644)


def test_append_accepts_a_value_with_mixed_type_keys():
    with SqliteBitemporalBackend(":memory:", wal=False) as store:
        store.append(BitemporalRecord.new(
            key="k", valid_time=datetime(2026, 4, 17, tzinfo=UTC),
            value={1: "a", "b": 2}, source="s", metadata={None: 1, "x": 2},
        ))
        loaded = store.latest("k")
        assert loaded.value == {"1": "a", "b": 2}
        assert loaded.metadata == {"null": 1, "x": 2}


def test_append_refuses_keys_that_collide_as_json():
    with SqliteBitemporalBackend(":memory:", wal=False) as store:
        with pytest.raises(ValueError, match="collide"):
            store.append(BitemporalRecord.new(
                key="k", valid_time=datetime(2026, 4, 17, tzinfo=UTC),
                value={1: "a", "1": "b"}, source="s",
            ))
        assert store.keys() == []


def _make_read_only(db):
    """chmod 0444, or skip where the runner can still write (root)."""
    os.chmod(db, 0o444)
    if os.access(db, os.W_OK):
        os.chmod(db, 0o644)
        pytest.skip("the runner can write a 0444 file")


def _seed_rows(db, rows):
    import sqlite3

    conn = sqlite3.connect(db)
    conn.executemany(
        "INSERT INTO bitemporal_records "
        "(record_id, key, valid_time, transaction_time, value_json, content_hash, "
        "parent_record_id) VALUES (?, 'k', ?, ?, ?, 'h', ?)",
        rows,
    )
    conn.commit()
    conn.close()


@pytest.mark.parametrize("read_only", [False, True])
def test_as_of_breaks_a_full_tie_by_insertion_order(tmp_path, read_only):
    """Both query paths return the first inserted of fully tied rows."""
    db = str(tmp_path / "tie.db")
    SqliteBitemporalBackend(db, wal=False).close()
    t = "2026-01-01T01:00:00+01:00"
    _seed_rows(db, [("A", t, t, "1", None), ("B", t, t, "2", None)])
    if read_only:
        _make_read_only(db)
    try:
        with SqliteBitemporalBackend(db, wal=False) as store:
            assert store._compare_in_utc is read_only
            assert store.latest("k").record_id == "A"
    finally:
        os.chmod(db, 0o644)


def test_read_only_store_prefers_a_correction_with_an_empty_parent_id(tmp_path):
    db = str(tmp_path / "ro_parent.db")
    SqliteBitemporalBackend(db, wal=False).close()
    t = "2026-01-01T01:00:00+01:00"
    _seed_rows(db, [("A", t, t, "1", None), ("B", t, t, "2", "")])
    _make_read_only(db)
    try:
        with SqliteBitemporalBackend(db, wal=False) as store:
            assert store.latest("k").record_id == "B"
    finally:
        os.chmod(db, 0o644)


def test_read_only_store_does_not_decode_rows_past_the_cutoff(tmp_path):
    db = str(tmp_path / "ro_decode.db")
    SqliteBitemporalBackend(db, wal=False).close()
    early, late = "2026-01-01T01:00:00+01:00", "2026-01-02T01:00:00+01:00"
    _seed_rows(db, [("A", early, early, "1", None)])
    import sqlite3

    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO bitemporal_records (record_id, key, valid_time, transaction_time,"
        " value_json, content_hash, parent_record_id)"
        " VALUES ('B', 'k', ?, ?, CAST(X'FF' AS TEXT), 'h', CAST(X'FF' AS TEXT))",
        (late, late),
    )
    conn.commit()
    conn.close()
    _make_read_only(db)
    try:
        with SqliteBitemporalBackend(db, wal=False) as store:
            cutoff = datetime(2026, 1, 1, 12, tzinfo=UTC)
            assert store.as_of("k", transaction_time=cutoff).record_id == "A"
    finally:
        os.chmod(db, 0o644)


@pytest.mark.skipif(not hasattr(__import__("time"), "tzset"), reason="needs time.tzset")
def test_as_of_reads_a_tzinfo_without_an_offset_as_utc(monkeypatch):
    """Not as local time: in India, local midnight is 18:30 UTC the day before."""
    import time
    from datetime import tzinfo

    class NoOffset(tzinfo):
        def utcoffset(self, dt):
            return None

        def dst(self, dt):
            return None

    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    try:
        midnight = datetime(2026, 4, 17, tzinfo=UTC)
        with SqliteBitemporalBackend(":memory:", wal=False) as store:
            store.append(BitemporalRecord.new(key="k", valid_time=midnight, value=1,
                                              source="s", transaction_time=midnight))
            cutoff = datetime(2026, 4, 17, tzinfo=NoOffset())
            assert store.as_of("k", transaction_time=cutoff) is not None
    finally:
        monkeypatch.undo()
        time.tzset()


def test_read_only_store_does_not_parse_times_of_rows_past_the_cutoff(tmp_path):
    db = str(tmp_path / "ro_parse.db")
    SqliteBitemporalBackend(db, wal=False).close()
    # B ends in +00:00, so opening the store does not try to rewrite it.
    early, late = "2026-01-01T01:00:00+01:00", "2026-01-03T00:00:00+00:00"
    _seed_rows(db, [("A", early, early, "1", None), ("B", "bad+00:00", late, "2", None)])
    _make_read_only(db)
    try:
        with SqliteBitemporalBackend(db, wal=False) as store:
            cutoff = datetime(2026, 1, 2, tzinfo=UTC)
            assert store.as_of("k", transaction_time=cutoff).record_id == "A"
    finally:
        os.chmod(db, 0o644)


@pytest.mark.parametrize("bad_value", ["CAST(X'FF2B30303A3030' AS TEXT)"])  # not UTF-8
@pytest.mark.parametrize("bad_column", ["transaction_time", "valid_time"])
def test_read_only_store_ignores_unreadable_times_the_other_cutoff_excludes(
    tmp_path, bad_column, bad_value
):
    """B is excluded by the cutoff on its readable column; its other column is
    never parsed or decoded."""
    import sqlite3

    db = str(tmp_path / "ro_unreadable.db")
    SqliteBitemporalBackend(db, wal=False).close()
    early = "2026-01-01T01:00:00+01:00"
    _seed_rows(db, [("A", early, early, "1", None)])
    good = "2026-01-03T00:00:00+00:00"
    other = "valid_time" if bad_column == "transaction_time" else "transaction_time"
    conn = sqlite3.connect(db)
    conn.execute(
        f"INSERT INTO bitemporal_records (record_id, key, {other}, {bad_column},"
        " value_json, content_hash)"
        f" VALUES ('B', 'k', ?, {bad_value}, '2', 'h')",
        (good,),
    )
    conn.commit()
    conn.close()
    _make_read_only(db)
    try:
        with SqliteBitemporalBackend(db, wal=False) as store:
            cutoff = datetime(2026, 1, 2, tzinfo=UTC)
            for cutoffs in ({other: cutoff}, {other: cutoff, bad_column: cutoff}):
                rec = store.as_of("k", **cutoffs)
                assert rec is not None and rec.record_id == "A"
    finally:
        os.chmod(db, 0o644)


def test_read_only_utf16_store_answers_as_of(tmp_path):
    import sqlite3

    db = str(tmp_path / "ro_utf16.db")
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA encoding = 'UTF-16le'")
    conn.execute("CREATE TABLE fix_encoding (x)")  # the encoding sticks once the file has content
    assert conn.execute("PRAGMA encoding").fetchone()[0] == "UTF-16le"
    conn.close()
    SqliteBitemporalBackend(db, wal=False).close()
    t = "2026-01-01T01:00:00+01:00"
    _seed_rows(db, [("A", t, t, "1", None)])
    _make_read_only(db)
    try:
        with SqliteBitemporalBackend(db, wal=False) as store:
            assert store._compare_in_utc
            assert store.latest("k").record_id == "A"
    finally:
        os.chmod(db, 0o644)


def test_read_only_store_does_not_read_invalid_utf8_as_a_time(tmp_path):
    """A time whose separator byte is not UTF-8 is unreadable, not a date."""
    import sqlite3

    db = str(tmp_path / "ro_sep.db")
    SqliteBitemporalBackend(db, wal=False).close()
    # A ends in +00:00 so opening skips it; the legacy row on another key
    # makes the store fall back to comparing in Python.
    legacy = "2026-01-01T01:00:00+01:00"
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO bitemporal_records (record_id, key, valid_time, transaction_time,"
        " value_json, content_hash) VALUES ('L', 'other', ?, ?, '0', 'h')",
        (legacy, legacy),
    )
    conn.execute(
        "INSERT INTO bitemporal_records (record_id, key, valid_time, transaction_time,"
        " value_json, content_hash) VALUES ('A', 'k', '2026-01-01T00:00:00+00:00',"
        " CAST(X'323032362D30312D3033FF30303A30303A30302B30303A3030' AS TEXT), '1', 'h')",
    )
    conn.commit()
    conn.close()
    _make_read_only(db)
    try:
        with SqliteBitemporalBackend(db, wal=False) as store:
            cutoff = datetime(2026, 1, 2, tzinfo=UTC)
            with pytest.raises(ValueError, match="unreadable"):
                store.as_of("k", transaction_time=cutoff, valid_time=cutoff)
    finally:
        os.chmod(db, 0o644)


def test_a_stored_time_that_is_not_text_is_unreadable():
    """A BLOB time reads as unreadable (ValueError), which the read-only
    cutoff filter skips, not as a TypeError."""
    from briefcase.bitemporal.backends.sqlite import _utc_instant

    with pytest.raises(ValueError, match="unreadable"):
        _utc_instant(b"2026-01-01T00:00:00+00:00")
