### Fixed
- `IcebergBitemporalBackend.history`, `as_of`, `latest` and `keys` raise when the table scan fails, instead of returning an empty result. An empty table still returns empty results.
- `BitemporalRecord.content_hash`, `ExaminerBundle.to_json`, the OPA router's cache key and the SQLite, Iceberg and kdb+ backends accept a dict whose keys Python cannot order (`{1: "a", "b": 2}`) and sort it by the keys JSON writes for them. Such a dict raises `ValueError` if two of its keys write the same JSON key (`{1: "a", "1": "b"}`). Every value that could be encoded before encodes to the same text, so stored hashes still verify.
- `SqliteBitemporalBackend` on a read-only store with legacy offsets compares times to the microsecond, not the millisecond, and reads the payload only of the rows it returns.
- `SqliteBitemporalBackend` reads a time whose `tzinfo` gives no UTC offset as UTC, not as the machine's local time.
- `SqliteBitemporalBackend.as_of` returns the first inserted of rows that tie on both times and on being a correction, on both the writable and read-only paths. It used to return either.

### Breaking
- `AsOfView` reads a naive `transaction_time` or `valid_time` as UTC in every method, and its `transaction_time` and `valid_time` properties return the aware time. Over `InMemoryBitemporalStore`, a view with a naive clamp used to raise `TypeError`; over SQLite, its `history` and `keys` raised.
