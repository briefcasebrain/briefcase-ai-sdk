### Fixed
- `AgentRouter.route` and `ExaminerBundle.build` choose the policy version in effect at the decision time. A version published before the decision but with a later `valid_from` is no longer applied; if no version is in effect, `route` raises `LookupError`.
