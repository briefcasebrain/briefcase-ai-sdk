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

from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Protocol, runtime_checkable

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

    def append(self, record: BitemporalRecord) -> None: ...

    def append_many(self, records: Iterable[BitemporalRecord]) -> None: ...

    def history(self, key: str) -> List[BitemporalRecord]: ...

    def latest(self, key: str) -> Optional[BitemporalRecord]: ...

    def as_of(
        self,
        key: str,
        *,
        transaction_time: Optional[datetime] = None,
        valid_time: Optional[datetime] = None,
    ) -> Optional[BitemporalRecord]: ...

    def keys(self) -> List[str]: ...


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


class InMemoryBitemporalStore:
    """Reference implementation. Thread-unsafe — wrap with a lock if needed."""

    def __init__(self) -> None:
        # key -> list of records in insertion order
        self._rows: Dict[str, List[BitemporalRecord]] = {}

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def append(self, record: BitemporalRecord) -> None:
        bucket = self._rows.setdefault(record.key, [])
        # Defensive: record_id must be unique even across keys.
        for existing in bucket:
            if existing.record_id == record.record_id:
                raise ValueError(
                    f"record_id {record.record_id!r} already present"
                )
        bucket.append(record)

    def append_many(self, records: Iterable[BitemporalRecord]) -> None:
        for r in records:
            self.append(r)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def history(self, key: str) -> List[BitemporalRecord]:
        return list(self._rows.get(key, ()))

    def latest(self, key: str) -> Optional[BitemporalRecord]:
        return self.as_of(key)

    def as_of(
        self,
        key: str,
        *,
        transaction_time: Optional[datetime] = None,
        valid_time: Optional[datetime] = None,
    ) -> Optional[BitemporalRecord]:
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
        return list(self._rows.keys())

    # Convenience helpers used by AsOfView and tests.
    def __len__(self) -> int:
        return sum(len(v) for v in self._rows.values())
