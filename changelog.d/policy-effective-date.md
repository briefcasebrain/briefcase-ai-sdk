### Fixed
- `AgentRouter.route` and `ExaminerBundle.build` choose the policy version in effect at the decision time. A version published before the decision but with a later `valid_from` is no longer applied; if no version is in effect, `route` raises `LookupError`. When only `as_of_transaction_time` is passed, the decision is timestamped at that time, so the bundle reconstructs the same version.
- `ExaminerBundle.build` raises `BundleIntegrityError` when the policy version it reconstructs differs from the version the decision used, instead of sealing the other version.

### Breaking
- `AgentRouter.route` raises `ValueError` for a timezone-naive `decided_at`.
