### Fixed
- `AsOfView` and `append_correction` compare times as UTC instants, so a clamp or correction inside a repeated local hour (a daylight-saving fall-back) no longer lets later records through or refuses a later correction.
- `PolicyRegistry` keeps an empty store it is given. An empty store is falsy, so the registry used to replace it with a new in-memory store and publish nothing to it.
- `SqliteBitemporalBackend.as_of` accepts a cutoff whose UTC form is past `datetime.max` (for example `datetime.max` at a negative offset) and returns `None` for one before `datetime.min`, instead of raising `OverflowError`.

### Breaking
- `PolicyRegistry.publish` raises `ValueError` when the version label was already published for that policy, including with identical content. Publish a change, or a corrected `valid_from`, under a new version. The check reads the store's `history` and is not atomic with the append, so concurrent publishers of one label can both succeed.
- `SqliteBitemporalBackend.append` raises `ValueError` instead of `OverflowError` for a time whose UTC form is outside the `datetime` range.
