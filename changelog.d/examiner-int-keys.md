### Fixed
- `ExaminerBundle.content_hash` is computed over the content as it reads back
  after `to_json`, so a bundle with non-string dict keys (for example
  `{2: ..., 10: ...}`) verifies both before and after export. The built bundle
  keeps its content as given. Every bundle that already verified after export
  keeps the same hash.
