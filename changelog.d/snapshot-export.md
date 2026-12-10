### Added
- `DecisionSnapshot.to_dict()` and the getters `snapshot_id`, `timestamp`, `error` and `error_type`. Before, Python could not read a stored decision's id, time, model parameters or error.
- `briefcase.storage.export_jsonl(backend, path, query=None, result_output=None)` writes stored decisions as schema-1.2 records (`snapshot_record` for one), so `drift baseline save`, `dataset from-records` and `replay` read them like captured records. Input and output values keep their JSON types.
