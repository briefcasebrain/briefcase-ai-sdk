"""
BitemporalStore — the append-only store protocol.

There is no ``update`` method by design. In a bitemporal model, every change
to knowledge is additive. Correcting a previously published value means
appending a new record with the same ``valid_time`` and a new
``transaction_time`` — see :func:`briefcase.bitemporal.append_correction`.

This module ships an in-memory reference implementation suitable for tests,
examples, and modest production use. Swap in a SQLite / kdb+ / Iceberg
backend by implementing the :class:`BitemporalStore` protocol; the
:class:`~briefcase.bitemporal.AsOfView` wrapper and replay code are
backend-agnostic.
"""

from __future__ import annotations

import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Protocol, runtime_checkable

from briefcase.bitemporal.record import BitemporalRecord


@runtime_checkable
class BitemporalStore(Protocol):
    """Append-only store of :class:`BitemporalRecord` rows.

    Implementations must satisfy:

    * ``append`` never mutates an existing record.
    * ``as_of`` returns the record whose ``transaction_time`` is the latest
      at or before the clamp, among records whose ``valid_time`` is at or
      before the clamp. This is the "what did we believe at time T" query.
    * ``history`` returns all records for a key in insertion order.
    * ``latest`` is equivalent to ``as_of`` with ``transaction_time=now``
      and no ``valid_time`` clamp.
    """

    def append(self, record: BitemporalRecord) -> None:
        """Append one entry to the store."""
        ...

    def append_many(self, records: Iterable[BitemporalRecord]) -> None:
        """Append the supplied records in iteration order."""
        ...

    def history(self, key: str) -> List[BitemporalRecord]:
        """Retrieve the versions recorded for a key."""
        ...

    def latest(self, key: str) -> Optional[BitemporalRecord]:
        """Return the latest visible version for the requested key."""
        ...

    def as_of(
        self,
        key: str,
        *,
        transaction_time: Optional[datetime] = None,
        valid_time: Optional[datetime] = None,
    ) -> Optional[BitemporalRecord]:
        """Look up the version visible at the requested time."""
        ...

    def keys(self) -> List[str]:
        """List the keys visible to this reader."""
        ...


class DuplicateValueError(ValueError):
    """``append_unique`` found a record of the same key holding the same value."""


@runtime_checkable
class UniqueAppendStore(Protocol):
    """A store that can refuse an append when the key already holds a value.

    ``record.value`` must be a dict holding a ``str`` under ``value_field``;
    anything else raises ``TypeError``. ``append_unique`` appends ``record``
    unless a record with the same key already has ``value[value_field]`` equal
    to ``record.value[value_field]``,
    and raises :class:`DuplicateValueError` instead. Both sides are compared as
    the store keeps them: a store that serializes values compares the
    serialized form. The check and the append
    are one atomic step for every writer the store serializes.
    """

    def append_unique(self, record: BitemporalRecord, *, value_field: str) -> None:
        """Append a new entry subject to the store's uniqueness constraint."""
        ...


def _unique_value(record: BitemporalRecord, value_field: str) -> str:
    """The string ``record.value[value_field]`` that ``append_unique`` checks.

    Raises ``TypeError`` when ``value_field`` is not a string, or the record
    value is not a dict holding a string under it.
    """
    if not isinstance(value_field, str):
        raise TypeError(f"value_field must be a str, not {type(value_field).__name__}")
    value = record.value
    if not isinstance(value, dict) or not isinstance(value.get(value_field), str):
        raise TypeError(f"append_unique needs a dict value with a str {value_field!r}")
    return value[value_field]


def _holds_value(value: Any, value_field: str, wanted: str) -> bool:
    """Whether a stored record value holds the string ``wanted`` under
    ``value_field``, by ``==``: an equal ``UserString`` matches, ``1`` does not.
    A value is read through its ``get``, as ``PolicyRegistry.publish`` read
    history, and an error from ``get`` propagates so the append does not
    happen; a value without ``get`` never matches."""
    get = getattr(value, "get", None)
    if not callable(get):
        return False
    return bool(get(value_field) == wanted)


def _duplicate(record: BitemporalRecord, value_field: str, wanted: str) -> DuplicateValueError:
    return DuplicateValueError(
        f"{record.key!r} already holds {value_field}={wanted!r}"
    )


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _instant(value: datetime) -> timedelta:
    """Exact position of ``value`` on the UTC timeline, as an offset from the epoch.

    Subtraction across time zones uses each side's UTC offset, so a repeated
    local hour orders correctly, and it cannot overflow at datetime limits.
    """
    if value.utcoffset() is None:
        raise TypeError("bitemporal times must be timezone-aware")
    return value - _EPOCH


def _at_or_before(a: datetime, b: datetime) -> bool:
    """``a <= b`` on the UTC timeline when both are aware.

    Two naive times compare by wall clock, and a naive time against an aware
    one raises ``TypeError``, as plain ``<=`` does.
    """
    if a.utcoffset() is not None and b.utcoffset() is not None:
        return _instant(a) <= _instant(b)
    return a <= b


# One lock for the writes of every in-memory store: copies, pickles and
# subclasses cannot end up with separate locks over shared rows.
_WRITES = threading.RLock()


def _reset_writes_lock() -> None:
    """A forked child gets a fresh lock: the parent's may be held by a thread
    that does not exist in the child."""
    global _WRITES
    _WRITES = threading.RLock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_writes_lock)


def _insert_into(rows: Dict[str, List[BitemporalRecord]], record: BitemporalRecord) -> None:
    """Append ``record`` to ``rows``; the caller holds ``_WRITES``."""
    bucket = rows.setdefault(record.key, [])
    # Defensive: record_id must be unique even across keys.
    for existing in bucket:
        if existing.record_id == record.record_id:
            raise ValueError(f"record_id {record.record_id!r} already present")
    bucket.append(record)


class InMemoryBitemporalStore:
    """Reference implementation. Writes of all in-memory stores share one lock,
    so ``append_unique`` is atomic across threads of one process."""

    def __init__(self) -> None:
        # key -> list of records in insertion order
        self._rows: Dict[str, List[BitemporalRecord]] = {}

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def append(self, record: BitemporalRecord) -> None:
        """Append one entry to the store."""
        with _WRITES:
            _insert_into(self._rows, record)

    def append_many(self, records: Iterable[BitemporalRecord]) -> None:
        """Append the supplied records in iteration order."""
        for r in records:
            self.append(r)

    def append_unique(self, record: BitemporalRecord, *, value_field: str) -> None:
        """Atomic check and append. Inserts directly rather than through
        ``append``, so a subclass that overrides ``append`` must override this
        too to apply its own rules."""
        wanted = _unique_value(record, value_field)
        with _WRITES:
            for existing in self._rows.get(record.key, ()):
                if _holds_value(existing.value, value_field, wanted):
                    raise _duplicate(record, value_field, wanted)
            _insert_into(self._rows, record)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def history(self, key: str) -> List[BitemporalRecord]:
        """Retrieve the versions recorded for a key."""
        return list(self._rows.get(key, ()))

    def latest(self, key: str) -> Optional[BitemporalRecord]:
        """Return the latest visible version for the requested key."""
        return self.as_of(key)

    def as_of(
        self,
        key: str,
        *,
        transaction_time: Optional[datetime] = None,
        valid_time: Optional[datetime] = None,
    ) -> Optional[BitemporalRecord]:
        """Look up the version visible at the requested time."""
        bucket = self._rows.get(key)
        if not bucket:
            return None

        # Filter first by transaction_time clamp: the system can only know
        # facts it had learned by the clamp.
        # Compare UTC instants: aware datetimes sharing a tzinfo compare by
        # wall clock, which misorders a repeated local hour.
        tx_clamp = _instant(transaction_time) if transaction_time is not None else None
        valid_clamp = _instant(valid_time) if valid_time is not None else None
        candidates: List[BitemporalRecord] = []
        for r in bucket:
            if tx_clamp is not None and _instant(r.transaction_time) > tx_clamp:
                continue
            if valid_clamp is not None and _instant(r.valid_time) > valid_clamp:
                continue
            candidates.append(r)

        if not candidates:
            return None

        # Among surviving candidates pick the one with the latest
        # transaction_time. If tied, prefer the latest valid_time; if still
        # tied, prefer the record whose parent_record_id points to another
        # (i.e. the correction wins over the corrected).
        def sort_key(r: BitemporalRecord):
            return (
                _instant(r.transaction_time),
                _instant(r.valid_time),
                1 if r.parent_record_id else 0,
            )

        return max(candidates, key=sort_key)

    def keys(self) -> List[str]:
        """List the keys visible to this reader."""
        return list(self._rows.keys())

    # Convenience helpers used by AsOfView and tests.
    def __len__(self) -> int:
        return sum(len(v) for v in self._rows.values())
