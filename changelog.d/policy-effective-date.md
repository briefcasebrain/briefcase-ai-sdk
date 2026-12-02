### Fixed
- `AgentRouter.route` and `ExaminerBundle.build` choose the policy version in effect at the decision time. A version published before the decision but with a later `valid_from` is no longer applied; if no version is in effect, `route` raises `LookupError`.

### Breaking
- `AgentRouter.route` raises `ValueError` for a timezone-naive `decided_at` or `as_of_transaction_time`.
- `AgentRouter.route` called with `as_of_transaction_time` and no `decided_at` timestamps the decision at that cutoff instead of now, so `ExaminerBundle.build` reconstructs the same policy version.
- `ExaminerBundle.build` raises `BundleIntegrityError` when the policy version it reconstructs differs from the version the decision used. Rebuilding a decision made by an earlier release that applied a not-yet-effective version now raises instead of sealing a different version.
