"""
SQLite-backed :class:`BitemporalStore` — the OSS durable reference.

Zero-setup persistence for single-node production and for the walkthrough
scripts that need durability across process restarts. Built on the
stdlib ``sqlite3`` module, so the dependency footprint is the same as
core Python.

Schema matches the target schema in ``docs/design/bitemporal-native.md``
so the future Rust-core implementation is a drop-in replacement (same
columns, same indexes, same triggers). Append-only enforcement is at
the DB layer via BEFORE UPDATE / BEFORE DELETE triggers — the store
cannot be corrupted by discipline lapses elsewhere in the application.

Concurrency
-----------
SQLite's default write serialization is sufficient for single-writer
workloads. For multi-writer setups, enable WAL
(``pragma journal_mode=wal``) and coordinate writers at the application
layer. ``append_unique`` checks and appends inside ``BEGIN IMMEDIATE``, which
holds the database write lock, so it is atomic across threads and processes
sharing one file, each process opening its own backend (a connection carried
across ``fork`` is not safe to use). A writer on another connection waits for
that lock up to the connection's busy timeout (5 s), then raises
``sqlite3.OperationalError`` (a connection sharing its cache with the lock
holder raises at once);
threads sharing one backend wait on its Python lock without a limit. For
true multi-writer analytics, use :class:`IcebergBitemporalBackend` or the
enterprise Postgres backend.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Union

from briefcase._logging import get_logger
from briefcase.bitemporal.record import BitemporalRecord
from briefcase.bitemporal.store import (
    _duplicate,
    _holds_value,
    _instant,
    _unique_value,
)
from briefcase.integrity.canonical import dumps_sorted

logger = get_logger(__name__)


def _is_readonly_error(exc: BaseException) -> bool:
    """Whether a sqlite3 error is 'the database cannot be written to'."""
    if not isinstance(exc, sqlite3.Error):
        return False
    if getattr(exc, "sqlite_errorname", "").startswith("SQLITE_READONLY"):
        return True
    return "readonly" in str(exc).lower() or "read-only" in str(exc).lower()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS bitemporal_records (
    record_id           TEXT PRIMARY KEY,
    key                 TEXT NOT NULL,
    valid_time          TEXT NOT NULL,
    transaction_time    TEXT NOT NULL,
    value_json          TEXT NOT NULL,
    source              TEXT,
    decision_id         TEXT,
    source_trust_level  TEXT,
    parent_record_id    TEXT REFERENCES bitemporal_records(record_id),
    metadata_json       TEXT,
    content_hash        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bt_key_tx
    ON bitemporal_records(key, transaction_time);
CREATE INDEX IF NOT EXISTS idx_bt_key_valid
    ON bitemporal_records(key, valid_time);
CREATE INDEX IF NOT EXISTS idx_bt_parent
    ON bitemporal_records(parent_record_id);

CREATE TRIGGER IF NOT EXISTS bitemporal_no_delete
BEFORE DELETE ON bitemporal_records
BEGIN
    SELECT RAISE(ABORT, 'bitemporal_records is append-only');
END;
"""

# Kept separate from _SCHEMA: the timestamp-normalization pass drops and
# recreates this trigger around its representation rewrite.
_UPDATE_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS bitemporal_no_update
BEFORE UPDATE ON bitemporal_records
BEGIN
    SELECT RAISE(ABORT, 'bitemporal_records is append-only');
END;
"""


def _iso(dt: datetime) -> str:
    """Normalize to a UTC ISO-8601 string so TEXT order equals time order.

    Raises ``ValueError`` for an aware time whose UTC form falls outside
    ``datetime.min``..``datetime.max``, which cannot be stored.
    """
    if dt.utcoffset() is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.astimezone(timezone.utc).isoformat()
    except OverflowError as exc:
        raise ValueError(f"{dt.isoformat()} is outside the UTC datetime range") from exc


_LAST_UTC = datetime.max.replace(tzinfo=timezone.utc)


def _cutoff_iso(dt: datetime) -> Union[str, bool]:
    """Bound text for an upper cutoff, from ``_iso``.

    A cutoff outside the UTC range gives ``True`` when it is past every
    storable time and ``False`` when it is before every storable time.
    """
    try:
        return _iso(dt)
    except ValueError:
        return dt > _LAST_UTC


def _parse_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _utc_instant(text: Any):
    """Stored timestamp text as its position on the UTC timeline. Raises
    ``ValueError`` for anything else, including text that was not UTF-8."""
    if not isinstance(text, str) or "\ufffd" in text:
        raise ValueError(f"unreadable timestamp {text!r}")
    return _instant(_parse_iso(text))


def _excluded(timed: Any, clamps: Any) -> bool:
    """Whether a cutoff excludes the row ``timed``, judged on the times that
    parse; an unparseable time neither excludes nor admits it."""
    for index, clamp in clamps:
        if clamp is None:
            continue
        try:
            if _utc_instant(timed[index]) > clamp:
                return True
        except ValueError:
            continue
    return False


_INSERT = """
INSERT INTO bitemporal_records (
    record_id, key, valid_time, transaction_time,
    value_json, source, decision_id, source_trust_level,
    parent_record_id, metadata_json, content_hash
) VALUES (
    :record_id, :key, :valid_time, :transaction_time,
    :value_json, :source, :decision_id, :source_trust_level,
    :parent_record_id, :metadata_json, :content_hash
)
"""


def _rollback_if_began(conn: sqlite3.Connection, began: bool) -> None:
    """Roll back the transaction a call began, if SQLite has not already."""
    if began and conn.in_transaction:
        conn.execute("ROLLBACK")


def _row_to_record(row: sqlite3.Row) -> BitemporalRecord:
    return BitemporalRecord(
        record_id=row["record_id"],
        key=row["key"],
        valid_time=_parse_iso(row["valid_time"]),
        transaction_time=_parse_iso(row["transaction_time"]),
        value=json.loads(row["value_json"]) if row["value_json"] is not None else None,
        source=row["source"],
        source_trust_level=row["source_trust_level"],
        decision=row["decision_id"],
        parent_record_id=row["parent_record_id"],
        metadata=(
            json.loads(row["metadata_json"])
            if row["metadata_json"] is not None
            else {}
        ),
    )


class SqliteBitemporalBackend:
    """Durable SQLite-backed :class:`BitemporalStore`.

    Parameters
    ----------
    path
        Filesystem path to the SQLite database. ``":memory:"`` for an
        ephemeral store suitable for tests.
    wal
        If True, enables WAL journaling on file-backed databases. WAL
        improves concurrent-reader performance at the cost of a separate
        journal file next to the database.
    """

    def __init__(self, path: str, *, wal: bool = True) -> None:
        self.path = path
        self._lock = threading.RLock()
        # Set when legacy non-UTC rows could not be rewritten (a read-only
        # store). Reads then load the key's rows and compare UTC instants in Python.
        self._compare_in_utc = False
        if path != ":memory:":
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(
            path,
            check_same_thread=False,
            detect_types=sqlite3.PARSE_DECLTYPES,
            isolation_level=None,  # autocommit; we manage explicit BEGIN
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if wal and path != ":memory:":
            try:
                self._conn.execute("PRAGMA journal_mode = WAL")
            except sqlite3.Error as exc:
                if not _is_readonly_error(exc):
                    raise
                logger.warning("%s is read-only; keeping its journal mode", path)
        self._conn.executescript(_SCHEMA)
        self._conn.executescript(_UPDATE_TRIGGER)
        self._normalize_legacy_timestamps()

    def _normalize_legacy_timestamps(self) -> None:
        """Rewrite valid_time/transaction_time strings stored by earlier
        versions (naive or non-UTC offsets) to the normalized UTC form, so
        the TEXT comparisons in as_of/history hold across all rows. The
        rewrite changes representation, not history, so the append-only
        UPDATE trigger is dropped for the transaction and recreated after."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT record_id, valid_time, transaction_time"
                " FROM bitemporal_records"
                " WHERE valid_time NOT LIKE '%+00:00'"
                " OR transaction_time NOT LIKE '%+00:00'"
            ).fetchall()
            if not rows:
                return
            updates = [
                (
                    _iso(_parse_iso(row["valid_time"])),
                    _iso(_parse_iso(row["transaction_time"])),
                    row["record_id"],
                )
                for row in rows
            ]
            try:
                self._conn.execute("BEGIN")
                self._conn.execute("DROP TRIGGER IF EXISTS bitemporal_no_update")
                self._conn.executemany(
                    "UPDATE bitemporal_records"
                    " SET valid_time = ?, transaction_time = ?"
                    " WHERE record_id = ?",
                    updates,
                )
                self._conn.execute(_UPDATE_TRIGGER.replace("IF NOT EXISTS ", ""))
                self._conn.execute("COMMIT")
            except Exception as exc:
                self._conn.execute("ROLLBACK")
                self._conn.executescript(_UPDATE_TRIGGER)
                if not _is_readonly_error(exc):
                    raise
                # An archived or read-only-mounted store still opens for
                # queries. The rows keep their original representation, so
                # as_of/history load all rows of the key and compare exact UTC
                # instants in Python: slower than the indexed SQL path.
                self._compare_in_utc = True
                logger.warning(
                    "%s is read-only, so %d legacy timestamp row(s) keep their "
                    "original offsets; as_of/history compare them in Python "
                    "instead, which cannot use the timestamp index.",
                    self.path,
                    len(updates),
                )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "SqliteBitemporalBackend":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def append(self, record: BitemporalRecord) -> None:
        self.append_many([record])

    def append_many(self, records: Iterable[BitemporalRecord]) -> None:
        records = list(records)
        if not records:
            return
        rows = [self._record_to_params(r) for r in records]
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.executemany(_INSERT, rows)
                self._conn.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                self._conn.execute("ROLLBACK")
                raise ValueError(str(exc)) from exc
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def append_unique(self, record: BitemporalRecord, *, value_field: str) -> None:
        _unique_value(record, value_field)
        params = self._record_to_params(record)
        # Check the field and label as they read back from value_json: a JSON
        # round trip joins an escaped surrogate pair into one character, and
        # two keys that serialize alike keep only the last value.
        field = json.loads(json.dumps(value_field))
        stored = json.loads(params["value_json"])
        wanted = stored.get(field)
        if not isinstance(wanted, str):
            raise TypeError(f"append_unique needs a dict value with a str {value_field!r}")
        with self._lock:
            # A transaction already open on this connection is not ours to
            # roll back; BEGIN then raises and the caller keeps its state.
            began = not self._conn.in_transaction
            try:
                # IMMEDIATE takes the write lock before the read, so no other
                # writer can commit between the check and the insert.
                self._conn.execute("BEGIN IMMEDIATE")
                for row in self._conn.execute(
                    "SELECT value_json FROM bitemporal_records WHERE key = ?",
                    (params["key"],),
                ):
                    if _holds_value(json.loads(row[0]), field, wanted):
                        raise _duplicate(record, value_field, wanted)
                self._conn.execute(_INSERT, params)
                self._conn.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                _rollback_if_began(self._conn, began)
                raise ValueError(str(exc)) from exc
            except BaseException:
                _rollback_if_began(self._conn, began)
                raise

    @staticmethod
    def _record_to_params(r: BitemporalRecord) -> Dict[str, Any]:
        return {
            "record_id": r.record_id,
            "key": r.key,
            "valid_time": _iso(r.valid_time),
            "transaction_time": _iso(r.transaction_time),
            "value_json": dumps_sorted(r.value),
            "source": r.source,
            "decision_id": r.decision,
            "source_trust_level": r.source_trust_level,
            "parent_record_id": r.parent_record_id,
            "metadata_json": dumps_sorted(r.metadata or {}),
            "content_hash": r.content_hash(),
        }

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def history(self, key: str) -> List[BitemporalRecord]:
        if self._compare_in_utc:
            timed = self._timed_rows(key)
            timed.sort(key=lambda t: (_utc_instant(t[0]), _utc_instant(t[1])))
            return [self._record_at(rowid) for _, _, _, rowid in timed]
        with self._lock:
            cur = self._conn.execute(
                """
                SELECT * FROM bitemporal_records
                WHERE key = ?
                ORDER BY transaction_time, valid_time
                """,
                (key,),
            )
            return [_row_to_record(row) for row in cur.fetchall()]

    def _timed_rows(self, key: str) -> List[Any]:
        """``(transaction_time, valid_time, is correction, rowid)`` for every
        row of ``key``, in insertion order. Payloads are not read; time text
        that is not valid UTF-8 comes back with replacement characters, so it
        fails to parse rather than to fetch."""
        with self._lock:
            factory = self._conn.text_factory
            self._conn.text_factory = lambda b: b.decode("utf-8", "replace")
            try:
                cur = self._conn.execute(
                    "SELECT rowid, transaction_time, valid_time,"
                    " parent_record_id IS NOT NULL AS is_correction"
                    " FROM bitemporal_records WHERE key = ? ORDER BY rowid",
                    (key,),
                )
                fetched = cur.fetchall()
            finally:
                self._conn.text_factory = factory
            return [
                (
                    row["transaction_time"],
                    row["valid_time"],
                    row["is_correction"],
                    row["rowid"],
                )
                for row in fetched
            ]

    def _record_at(self, rowid: int) -> BitemporalRecord:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM bitemporal_records WHERE rowid = ?", (rowid,)
            ).fetchone()
        return _row_to_record(row)

    def latest(self, key: str) -> Optional[BitemporalRecord]:
        return self.as_of(key)

    def as_of(
        self,
        key: str,
        *,
        transaction_time: Optional[datetime] = None,
        valid_time: Optional[datetime] = None,
    ) -> Optional[BitemporalRecord]:
        if self._compare_in_utc:
            return self._as_of_in_python(key, transaction_time, valid_time)
        sql = ["SELECT * FROM bitemporal_records WHERE key = ?"]
        params: List[Any] = [key]
        for column, cutoff in (("transaction_time", transaction_time), ("valid_time", valid_time)):
            if cutoff is None:
                continue
            cutoff_text = _cutoff_iso(cutoff)
            if cutoff_text is True:
                continue
            if cutoff_text is False:
                return None
            sql.append(f"AND {column} <= ?")
            params.append(cutoff_text)
        # Order picks the correction-wins-over-corrected tuple; LIMIT 1.
        sql.append(
            "ORDER BY transaction_time DESC, valid_time DESC, "
            "(CASE WHEN parent_record_id IS NOT NULL THEN 1 ELSE 0 END) DESC, "
            "rowid ASC LIMIT 1"
        )
        with self._lock:
            cur = self._conn.execute(" ".join(sql), params)
            row = cur.fetchone()
            return _row_to_record(row) if row else None

    def _as_of_in_python(
        self,
        key: str,
        transaction_time: Optional[datetime],
        valid_time: Optional[datetime],
    ) -> Optional[BitemporalRecord]:
        """``as_of`` for rows that keep their original offsets: compares exact
        UTC instants in Python, reading a naive cutoff as UTC like ``_iso``,
        and picks the same row as the SQL path."""
        tx_clamp, vt_clamp = (
            _instant(c if c.utcoffset() is not None else c.replace(tzinfo=timezone.utc))
            if c is not None else None
            for c in (transaction_time, valid_time)
        )
        # A row any readable time excludes is dropped without parsing the
        # rest; a time that cannot be parsed raises only for a row that stays.
        rows = [
            t for t in self._timed_rows(key)
            if not _excluded(t, ((0, tx_clamp), (1, vt_clamp)))
        ]
        candidates = [
            (_utc_instant(tx), _utc_instant(vt), is_correction, rowid)
            for tx, vt, is_correction, rowid in rows
        ]
        if not candidates:
            return None
        # max() keeps the first of equal keys, the lowest rowid, as the SQL
        # ORDER BY does.
        best = max(candidates, key=lambda t: (t[0], t[1], t[2]))
        return self._record_at(best[3])

    def keys(self) -> List[str]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT DISTINCT key FROM bitemporal_records ORDER BY key"
            )
            return [row["key"] for row in cur.fetchall()]

    def __len__(self) -> int:
        with self._lock:
            cur = self._conn.execute("SELECT COUNT(*) AS n FROM bitemporal_records")
            return int(cur.fetchone()["n"])
