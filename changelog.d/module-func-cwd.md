### Fixed
- `drift baseline save/check --embed` and `replay run --scorer` import `MODULE:FUNC` from the current directory, as `eval run --target` already did, so a project's own module resolves without `PYTHONPATH`. Errors name the flag and say whether the module, the attribute or callability is the problem.
