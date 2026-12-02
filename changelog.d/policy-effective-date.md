### Fixed
- `AgentRouter.route` and `ExaminerBundle.build` choose the policy version in effect at the decision time. A version published before the decision but with a later `valid_from` is no longer applied; if no version is in effect, `route` raises `LookupError`. Times are compared in UTC, so a repeated local hour cannot select a version that is not yet in effect.

### Breaking
- `AgentRouter.route` raises `ValueError` for a timezone-naive `decided_at` or `as_of_transaction_time`.
- `AgentRouter.route` called with `decided_at` and no `as_of_transaction_time` only sees versions published by `decided_at`, matching `ExaminerBundle.build`. Tests that pin `decided_at` must publish their policy no later than it.
- `AgentRouter.route` called with `as_of_transaction_time` and no `decided_at` timestamps the decision at that cutoff instead of now, so `ExaminerBundle.build` reconstructs the same policy version.
- `ExaminerBundle.build` raises `BundleIntegrityError` when the policy version it reconstructs is missing or differs from the version the decision used, instead of sealing `policy=None` or another version. Rebuilding a decision made by an earlier release that applied a not-yet-effective version now raises.
