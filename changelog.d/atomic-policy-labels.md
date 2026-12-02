### Added
- `briefcase.bitemporal.UniqueAppendStore`, an optional store protocol with
  `append_unique(record, *, value_field)`, which appends a record unless the
  same key already holds that string value under `value_field`, and raises
  `DuplicateValueError` (a `ValueError`) instead. `InMemoryBitemporalStore`
  implements it atomically across threads, and `SqliteBitemporalBackend`
  across threads and processes sharing one file.

### Changed
- `PolicyRegistry.publish` refuses a reused string version label atomically
  on the in-memory and SQLite stores, so concurrent publishers of one label
  cannot both succeed once every publisher sharing the store runs this
  release. On Iceberg and kdb+ stores, and for a non-string label, the check is
  still not atomic. The
  error is now `DuplicateValueError`, a subclass of the `ValueError` it raised
  before.
- `InMemoryBitemporalStore` writes hold a lock, so `append`, `append_many` and
  `append_unique` are safe to call from several threads. `append_many` locks
  each record, not the batch.
