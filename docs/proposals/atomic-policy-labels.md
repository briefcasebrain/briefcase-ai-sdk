# Atomic policy version labels

Status: implemented in 7.1.0.

## Problem

`PolicyRegistry.publish` refuses a version label that is already published
(`briefcase/routing/policy.py`, `publish`). It reads the store's `history`,
then appends. The two steps are separate, so two publishers can both read "not
published" and both append the same label: two threads sharing one
`InMemoryBitemporalStore`, two processes sharing one SQLite file, or two
writers on one Iceberg table or kdb+ table.

A decision names its policy by label. Two versions under one label let
`ExaminerBundle.build` seal policy content the decision did not use.

## Proposal

Add one optional store operation and use it from `publish` when the store has
it and the version label is a `str`.

```python
def append_unique(self, record: BitemporalRecord, *, value_field: str) -> None:
    """Append ``record`` unless a record with the same key already has the same
    ``value[value_field]``. Raises ``DuplicateValueError`` (a ``ValueError``)
    instead. The check and the append are one atomic step."""
```

- `value_field` names a top-level key of `record.value`. Its value must be a
  `str`. Version labels are strings. The in-memory store compares Python strings
  exactly. SQLite compares the field and label as they read back from the
  stored JSON, so an escaped surrogate pair and the character it encodes are
  one label there.
- `BitemporalStore` (the protocol) stays as it is. `append_unique` is a
  separate `runtime_checkable` protocol, `UniqueAppendStore`, so third-party
  stores keep working.
- `publish` calls `append_unique(record, value_field="version")` when the
  store implements it and the label is a `str`. Otherwise it keeps the current check, and the docstring
  names the stores for which the check is not atomic.

## Per backend

| Backend | Mechanism | Atomic across |
|---|---|---|
| `InMemoryBitemporalStore` | One module-level re-entrant lock shared by every in-memory store, held by `append` and `append_unique`; `append_many` takes it per record. Sharing one lock means copies, pickles and subclasses never hold separate locks over shared rows. `append_unique` inserts without calling `append`, so a subclass's `append` override does not run inside the lock. | Threads in one process |
| `SqliteBitemporalBackend` | `BEGIN IMMEDIATE`, then reads the key's `value_json` rows and compares in Python, then `INSERT`, then `COMMIT`. `BEGIN IMMEDIATE` takes the database write lock, so a second writer waits until the first commits. A writer on another connection waits up to its busy timeout (5 s) and then raises `OperationalError` (a connection sharing its cache with the lock holder raises at once); threads sharing one backend wait on its Python lock without a limit. Comparing in Python keeps the match exact: a stored `1` does not equal `"1"`, which `json_extract` would leave to SQLite's type rules. | Threads and processes on one file |
| `IcebergBitemporalBackend` | Not implemented. Measured on pyiceberg 0.12.0 with `SqlCatalog`: an append from a table object loaded before another writer's commit retries and commits on top of it ("Commit failed due to a concurrent update, retrying"). A check-then-append therefore needs a commit that asserts the snapshot it read and does not retry. pyiceberg does not expose that in a stable way from 0.9 to 0.12. | Not atomic; `publish` keeps the current check |
| `KdbBitemporalBackend` | Not implemented in the first cut. A single q lambda that checks and upserts would be atomic, because a q process runs one message at a time. It cannot be verified here without a kdb+ process. | Not atomic; `publish` keeps the current check |

## Tests

- In memory: 16 threads publish one label behind a `threading.Barrier`, with each
  insert slowed down. Exactly one succeeds and 15 raise
  `DuplicateValueError`. With the lock removed, the test was observed to fail.
- SQLite: 4 processes (`multiprocessing`, spawn) publish one label to one
  file. Exactly one new record is stored. With `BEGIN IMMEDIATE` replaced by
  `BEGIN`, the test was observed to fail. Both tests depend on the scheduler
  overlapping the callers, so a serialized schedule can pass without the guard.
- `publish` uses `append_unique` when present and the label is a `str`, and
  the read-then-append check otherwise. Covered by a store stub without the method.
- A pickled and restored `PolicyRegistry` over an in-memory store still
  publishes and refuses a reused label.

## Not covered

- Labels already duplicated by an earlier release stay duplicated. The
  operation prevents new duplicates only.
- Iceberg and kdb+ publishers remain non-atomic until their mechanisms are
  verified against a real catalog and a real q process.

## Release

Additive. A minor release (7.1.0): a new optional protocol, a new exception
subclass of `ValueError`, and no change to existing signatures.
