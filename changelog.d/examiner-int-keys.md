### Fixed
- `ExaminerBundle.build` stores the decision, policy and evidence as `to_json`
  writes them, so a bundle whose content has non-string dict keys (for example
  `{2: ..., 10: ...}`) still verifies after export. Bundles whose keys are all
  strings get the same `content_hash` as before.
