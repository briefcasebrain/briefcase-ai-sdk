### Fixed

- `Sanitizer.enabled` now reports the `set_enabled` setting. It used to test whether a sample e-mail address was redacted, so it read `False` after `remove_pattern("email")`.
- `briefcase-ai run submit --revision` says what it does: its help reads "Kept in the local run record; not sent to the engine", and setting it prints a note on stderr. It used to claim to pin a commit.
