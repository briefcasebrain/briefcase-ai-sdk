### Fixed
- `ExaminerBundle.build` replaces each non-string dict key in the decision,
  policy and evidence with the string key JSON writes for it, so a bundle with
  keys like `{2: ..., 10: ...}` still verifies after `to_json`. Two keys that
  write the same JSON key raise `ValueError`. Bundles whose keys are all
  strings get the same `content_hash` as before.
