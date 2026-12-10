### Fixed

- `Sanitizer.enabled` now reports the `set_enabled` setting. It used to test whether a sample e-mail address was redacted, so it read `False` after `remove_pattern("email")`.
- `briefcase-ai run submit --revision` no longer claims to pin a commit: the value never reached the engine. Its help and a stderr note now say to pass the commit as `--repository`, which is sent as the candidate ref; `run inspect` shows a stored revision as not sent.
