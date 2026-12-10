"""snapshot_record shape, without the native extension."""

import pytest

from briefcase.storage.export import snapshot_record


class Decision:
    def __init__(self, **extra):
        self.d = {"metadata": {"snapshot_id": "s1", "timestamp": "2026-01-01T00:00:00Z"},
                  "function_name": "score", "inputs": [{"name": "x", "value": {"a": 1}}],
                  "outputs": [{"name": "band", "value": "low"}], "execution_time_ms": 250.0,
                  "tags": {"k": "v"}, "error": None, **extra}

    def to_dict(self):
        return self.d


def test_record_fields_and_end_time():
    rec = snapshot_record(Decision(), result_output="band")
    assert rec["decision_id"] == "s1" and rec["inputs"] == {"x": {"a": 1}}
    assert rec["outputs"] == {"band": "low", "result": "low"}
    assert rec["ended_at"] == "2026-01-01T00:00:00.250000+00:00"
    assert "model_parameters" not in rec


def test_unknown_result_output_names_the_outputs():
    with pytest.raises(KeyError, match="band"):
        snapshot_record(Decision(), result_output="probability")
