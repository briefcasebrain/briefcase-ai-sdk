### Added
- `briefcase-ai eval run --metric auc|brier|logloss` scores probability outputs against 0/1 references, per target, in the table, the JSON and the `eval.run` record.
- `briefcase-ai eval run --compare BASELINE --min-gain G` gates every other target on a paired bootstrap interval of its metric gain over BASELINE (`--ci`, `--resamples`, `--seed`, and `--cluster-by KEY` to resample whole groups of correlated cases). Pass rate cannot tell a real gain from noise, or a leaky target from a sound one; this gate can.
- `EvalRun(metrics=...)` adds `metrics` and `metric_cases` to the run summary; `log_case` takes `prediction=` and `label=` when outputs are digests.
