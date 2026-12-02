"""append_unique: the check for an existing value and the append are one step."""

from __future__ import annotations

import copy
import multiprocessing
import pickle
import sqlite3
import threading
import time
from datetime import datetime, timezone

import pytest

from briefcase.bitemporal import (
    BitemporalRecord,
    DuplicateValueError,
    InMemoryBitemporalStore,
    UniqueAppendStore,
)
from briefcase.bitemporal import store as store_module
from briefcase.bitemporal.backends import SqliteBitemporalBackend
from briefcase.bitemporal.backends import sqlite as sqlite_module


UTC = timezone.utc
T0 = datetime(2026, 4, 17, tzinfo=UTC)


def _record(label, key="policy:p"):
    return BitemporalRecord.new(
        key=key, valid_time=T0, value={"version": label}, source="test"
    )


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):
    if request.param == "memory":
        yield InMemoryBitemporalStore()
    else:
        with SqliteBitemporalBackend(str(tmp_path / "s.db")) as s:
            yield s


def test_both_stores_implement_the_protocol(store):
    assert isinstance(store, UniqueAppendStore)


def test_appends_a_new_value_and_refuses_a_repeated_one(store):
    store.append_unique(_record("1"), value_field="version")
    store.append_unique(_record("2"), value_field="version")
    with pytest.raises(DuplicateValueError, match="'1'"):
        store.append_unique(_record("1"), value_field="version")
    assert [r.value["version"] for r in store.history("policy:p")] == ["1", "2"]


def test_the_same_value_under_another_key_is_allowed(store):
    store.append_unique(_record("1"), value_field="version")
    store.append_unique(_record("1", key="policy:q"), value_field="version")
    assert len(store.history("policy:q")) == 1


def test_compares_exactly_not_by_json_equivalence(store):
    store.append(BitemporalRecord.new(
        key="policy:p", valid_time=T0, value={"version": 1}, source="test"))
    store.append(BitemporalRecord.new(
        key="policy:p", valid_time=T0, value=["1"], source="test"))
    store.append_unique(_record("1"), value_field="version")
    assert len(store.history("policy:p")) == 3


def test_duplicate_value_error_is_a_value_error():
    assert issubclass(DuplicateValueError, ValueError)


@pytest.mark.parametrize(
    "value, field",
    [({"version": 1}, "version"), ({"other": "1"}, "version"), ("1", "version"),
     ({"version": "1"}, 1)],
)
def test_refuses_a_value_that_is_not_a_string_field(store, value, field):
    record = BitemporalRecord.new(key="policy:p", valid_time=T0, value=value, source="test")
    with pytest.raises(TypeError):
        store.append_unique(record, value_field=field)
    assert store.history("policy:p") == []


class _Tenant(InMemoryBitemporalStore):
    __slots__ = ("tenant",)

    def __init__(self, tenant):
        super().__init__()
        self.tenant = tenant


@pytest.fixture
def slow_insert(monkeypatch):
    """Wait before each in-memory insert, so concurrent callers all finish
    their check before any of them inserts unless something serializes them."""
    real = store_module._insert_into

    def slow(rows, record):
        time.sleep(0.05)
        real(rows, record)

    monkeypatch.setattr(store_module, "_insert_into", slow)


def _race(stores, label="1"):
    """Publish ``label`` from one thread per store, all released together."""
    barrier = threading.Barrier(len(stores))
    outcomes = []

    def publish(store):
        barrier.wait(10)
        try:
            store.append_unique(_record(label), value_field="version")
            outcomes.append("ok")
        except DuplicateValueError:
            outcomes.append("duplicate")

    threads = [threading.Thread(target=publish, args=(s,), daemon=True) for s in stores]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 30
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    assert not any(t.is_alive() for t in threads)
    return sorted(outcomes)


def test_in_memory_threads_publish_one_label_once(slow_insert):
    store = InMemoryBitemporalStore()
    assert _race([store] * 16) == ["duplicate"] * 15 + ["ok"]
    assert [r.value["version"] for r in store.history("policy:p")] == ["1"]


def test_stores_restored_together_share_rows_and_refuse_together(slow_insert):
    original = InMemoryBitemporalStore()
    pair = pickle.loads(pickle.dumps((original, copy.copy(original))))
    assert pair[0]._rows is pair[1]._rows
    assert _race(list(pair) * 4) == ["duplicate"] * 7 + ["ok"]


def test_a_child_forked_while_a_thread_holds_the_lock_can_write():
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("no fork start method")
    held, release = threading.Event(), threading.Event()

    def hold():
        with store_module._WRITES:
            held.set()
            release.wait(30)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert held.wait(5)
    try:
        child = multiprocessing.get_context("fork").Process(target=_append_one)
        child.start()
        child.join(10)
        alive = child.is_alive()
        if alive:
            child.terminate()
            child.join(10)
    finally:
        release.set()
        holder.join(10)
    assert not alive and child.exitcode == 0


def _append_one():
    InMemoryBitemporalStore().append(_record("1"))


def test_in_memory_store_pickles_and_keeps_refusing():
    store = InMemoryBitemporalStore()
    store.append_unique(_record("1"), value_field="version")
    copy = pickle.loads(pickle.dumps(store))
    with pytest.raises(DuplicateValueError):
        copy.append_unique(_record("1"), value_field="version")
    copy.append_unique(_record("2"), value_field="version")
    assert len(copy) == 2


# pickle.dumps(InMemoryBitemporalStore() with _rows {"policy:p": []}, protocol=2)
# as written by briefcase-ai 7.0.0, whose store had no lock.
_PICKLE_7_0_0 = (
    b"\x80\x02cbriefcase.bitemporal.store\nInMemoryBitemporalStore\nq\x00)\x81q\x01}q\x02"
    b"X\x05\x00\x00\x00_rowsq\x03}q\x04X\x08\x00\x00\x00policy:pq\x05]q\x06ssb."
)


def test_a_store_pickled_by_7_0_0_unpickles_with_a_lock():
    copy = pickle.loads(_PICKLE_7_0_0)
    copy.append_unique(_record("1"), value_field="version")
    with pytest.raises(DuplicateValueError):
        copy.append_unique(_record("1"), value_field="version")


class _Locked(InMemoryBitemporalStore):
    """A subclass that wraps ``append`` in a lock of its own, as 7.0.0 allowed."""

    def __init__(self, holding):
        super().__init__()
        self._lock = threading.Lock()
        self._holding = holding

    def append(self, record):
        with self._lock:
            self._holding.set()
            time.sleep(0.1)  # append_unique takes the store lock meanwhile
            super().append(record)


def _lock_order_probe():
    holding = threading.Event()
    store = _Locked(holding)
    first = threading.Thread(target=store.append, args=(_record("1"),))
    first.start()
    holding.wait(5)
    store.append_unique(_record("2"), value_field="version")
    first.join()
    assert len(store) == 2


def test_a_subclass_with_its_own_lock_attribute_does_not_deadlock():
    # In a child process, so a deadlock cannot leave this process's lock held.
    child = multiprocessing.get_context("spawn").Process(target=_lock_order_probe)
    child.start()
    child.join(30)
    alive = child.is_alive()
    if alive:
        child.terminate()
        child.join(10)
    assert not alive and child.exitcode == 0


def test_sqlite_does_not_roll_back_a_transaction_it_did_not_begin(tmp_path):
    with SqliteBitemporalBackend(str(tmp_path / "s.db")) as store:
        store._conn.execute("BEGIN")
        store._conn.execute(sqlite_module._INSERT, store._record_to_params(_record("0")))
        with pytest.raises(sqlite3.OperationalError):
            store.append_unique(_record("1"), value_field="version")
        assert store._conn.in_transaction
        store._conn.execute("COMMIT")
        assert [r.value["version"] for r in store.history("policy:p")] == ["0"]


def test_sqlite_compares_the_field_as_stored(tmp_path):
    field = "\ud83d\ude00"

    def record():
        return BitemporalRecord.new(
            key="policy:p", valid_time=T0, value={field: "1"}, source="test")

    with SqliteBitemporalBackend(str(tmp_path / "s.db")) as store:
        store.append_unique(record(), value_field=field)
        with pytest.raises(DuplicateValueError):
            store.append_unique(record(), value_field=field)
        assert len(store) == 1


def test_sqlite_checks_the_value_that_is_stored(tmp_path):
    # Both keys serialize as the same JSON key, so the row stores "two".
    value = {"\ud83d\ude00": "one", "\U0001f600": "two"}

    def record():
        return BitemporalRecord.new(key="policy:p", valid_time=T0, value=dict(value), source="test")

    with SqliteBitemporalBackend(str(tmp_path / "s.db")) as store:
        store.append_unique(record(), value_field="\ud83d\ude00")
        with pytest.raises(DuplicateValueError, match="'two'"):
            store.append_unique(record(), value_field="\ud83d\ude00")
        assert len(store) == 1


def test_copies_keep_refusing_and_deep_copies_are_independent():
    store = InMemoryBitemporalStore()
    store.append(_record("0"))
    shallow = copy.copy(store)
    assert shallow._rows is store._rows
    with pytest.raises(DuplicateValueError):
        shallow.append_unique(_record("0"), value_field="version")
    deep = copy.deepcopy(store)
    deep.append_unique(_record("1"), value_field="version")
    assert len(deep) == 2 and len(store) == 1


def test_a_slotted_subclass_keeps_its_slots_through_pickle():
    restored = pickle.loads(pickle.dumps(_Tenant("acme")))
    assert restored.tenant == "acme"
    restored.append_unique(_record("1"), value_field="version")


def test_append_many_does_not_hold_the_lock_between_records():
    store = InMemoryBitemporalStore()
    appended = threading.Event()

    def records():
        yield _record("0")
        other = threading.Thread(target=lambda: (store.append(_record("x")), appended.set()))
        other.start()
        assert appended.wait(5)
        other.join(5)
        yield _record("1")

    store.append_many(records())
    assert [r.value["version"] for r in store.history("policy:p")] == ["0", "x", "1"]


def test_sqlite_compares_the_label_as_stored(tmp_path):
    with SqliteBitemporalBackend(str(tmp_path / "s.db")) as store:
        store.append_unique(_record("\ud83d\ude00"), value_field="version")
        with pytest.raises(DuplicateValueError):
            store.append_unique(_record("\ud83d\ude00"), value_field="version")
        assert len(store) == 1


def test_sqlite_leaves_no_transaction_open_after_a_failure(tmp_path, monkeypatch):
    with SqliteBitemporalBackend(str(tmp_path / "s.db")) as store:
        store.append_unique(_record("1"), value_field="version")
        with pytest.raises(DuplicateValueError):
            store.append_unique(_record("1"), value_field="version")
        assert not store._conn.in_transaction

        def interrupt(*args):
            raise KeyboardInterrupt

        monkeypatch.setattr(sqlite_module, "_holds_value", interrupt)
        with pytest.raises(KeyboardInterrupt):
            store.append_unique(_record("2"), value_field="version")
        assert not store._conn.in_transaction
        monkeypatch.undo()
        store.append(_record("3"))
        assert [r.value["version"] for r in store.history("policy:p")] == ["1", "3"]


def test_sqlite_reports_the_error_when_sqlite_already_rolled_back(tmp_path):
    with SqliteBitemporalBackend(str(tmp_path / "s.db")) as store:
        store._conn.execute(
            "CREATE TRIGGER refuse BEFORE INSERT ON bitemporal_records"
            " BEGIN SELECT RAISE(ROLLBACK, 'refused by trigger'); END"
        )
        with pytest.raises(ValueError, match="refused by trigger"):
            store.append_unique(_record("1"), value_field="version")
        assert not store._conn.in_transaction


def _publish_in_child(path, barrier, results):
    real = sqlite_module._holds_value

    def slow(*args):
        time.sleep(0.2)
        return real(*args)

    sqlite_module._holds_value = slow
    store = SqliteBitemporalBackend(path)
    barrier.wait(30)
    try:
        store.append_unique(_record("1"), value_field="version")
        results.put("ok")
    except DuplicateValueError:
        results.put("duplicate")
    except Exception as exc:  # reported to the parent, which fails the test
        results.put(f"{type(exc).__name__}: {exc}")
    finally:
        store.close()


def test_sqlite_processes_publish_one_label_once(tmp_path):
    path = str(tmp_path / "shared.db")
    with SqliteBitemporalBackend(path) as seed:
        seed.append(_record("0"))
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(4)
    results = ctx.Queue()
    children = [
        ctx.Process(target=_publish_in_child, args=(path, barrier, results))
        for _ in range(4)
    ]
    for child in children:
        child.start()
    try:
        outcomes = sorted(results.get(timeout=60) for _ in children)
    finally:
        for child in children:
            child.join(10)
            if child.is_alive():
                child.terminate()
                child.join(10)
    assert outcomes == ["duplicate"] * 3 + ["ok"]
    with SqliteBitemporalBackend(path) as store:
        assert [r.value["version"] for r in store.history("policy:p")] == ["0", "1"]


def test_an_error_reading_a_stored_value_stops_the_append():
    class Listy(list):
        def get(self, i):
            return self[i]

    store = InMemoryBitemporalStore()
    store.append(BitemporalRecord.new(
        key="policy:p", valid_time=T0, value=Listy(["1"]), source="test"))
    with pytest.raises(TypeError):
        store.append_unique(_record("1"), value_field="version")
    assert len(store) == 1
