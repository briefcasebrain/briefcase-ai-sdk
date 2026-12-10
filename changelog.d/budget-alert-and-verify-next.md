### Fixed
- `CostCalculator.check_budget(...).alert_message` reports the percentage used (`Budget is 85% used - warning`); it multiplied an already-scaled percentage by 100.
- `briefcase-ai verify` on a hash-chain JSONL file no longer suggests `bundle create --from` that file, which fails because the file holds hashes without records; it says that evidence bundles need a chained store.
