### Added
- `briefcase.drift.baseline`: two embedding signals when `embed=` is given. `output_embedding.spread` reports the window's total variance over the baseline's (a narrowing or widening of answers), and `output_embedding.shift` weights the centroid move by how rare its direction is for the baseline and names the window records most aligned with it. Both run in the Rust core.
- `briefcase-ai drift check --require SIGNAL` (repeatable, globs allowed): exit 1 unless the named signals were scored, so a CI job missing `--embed` or the native extension fails instead of passing.
- `briefcase-ai drift validity` and `briefcase.drift.baseline.validity_window`: replay records to see how many a baseline stays valid for before a window needs attention.
- `@briefcase-ai/runtime/drift`: the same embedding drift kernel for TypeScript (`buildProfile`, `check`, `validity`), pinned to the Rust kernel by shared vectors in `tests/vectors/embedding_drift.json`.
