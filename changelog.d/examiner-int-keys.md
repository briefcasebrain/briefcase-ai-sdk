### Fixed
- `ExaminerBundle.content_hash` and `examiner_content_hash` hash the content as
  it reads back after `to_json`, so a bundle with non-string dict keys (for
  example `{2: ..., 10: ...}`) verifies both before and after export. The built
  bundle keeps its content as given, and every bundle that already verified
  after export keeps the same hash. Content whose JSON would hold two members
  with one name raises `ValueError`.
- `verify_bundle` splits `records.jsonl` on newlines only, as the TypeScript
  verifier does, so a record holding U+2028 or another Unicode line break is no
  longer reported as `malformed_record`.
