"""snapshot_record shape, without the native extension."""

import json

import pytest

from briefcase.storage.export import export_jsonl, snapshot_record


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
    assert rec["outputs"] == {"result": "'low'"} and rec["named_outputs"] == {"band": "low"}
    assert rec["ended_at"] == "2026-01-01T00:00:00.250000+00:00"
    assert "model_parameters" not in rec


def test_unknown_result_output_names_the_outputs():
    with pytest.raises(KeyError, match="band"):
        snapshot_record(Decision(), result_output="probability")


def test_nanosecond_timestamps_are_normalised_so_every_python_parses_them():
    rec = snapshot_record(Decision(metadata={"snapshot_id": "s1", "timestamp": "2026-12-10T00:48:21.092572123Z"}))
    assert rec["started_at"] == "2026-12-10T00:48:21.092572+00:00"
    assert rec["ended_at"] == "2026-12-10T00:48:21.342572+00:00"


def test_short_fractions_and_lowercase_z_are_parsed():
    for stamp, start in (("2026-12-10T00:48:21.5Z", "2026-12-10T00:48:21.500000+00:00"),
                         ("2026-12-10T00:48:21.1234z", "2026-12-10T00:48:21.123400+00:00")):
        rec = snapshot_record(Decision(metadata={"snapshot_id": "s1", "timestamp": stamp}))
        assert rec["started_at"] == start and "ended_at" in rec


def test_a_non_finite_duration_omits_the_end_time():
    rec = snapshot_record(Decision(execution_time_ms=float("nan")))
    assert "ended_at" not in rec and rec["started_at"]


def test_an_empty_error_message_without_a_type_is_still_an_error():
    rec = snapshot_record(Decision(error="", error_type=None))
    assert rec["status"] == "error"


def test_an_errored_decision_is_an_error_even_with_an_empty_message():
    rec = snapshot_record(Decision(error="", error_type="RuntimeError", outputs=[]), result_output="band")
    assert rec["status"] == "error" and rec["error_type"] == "RuntimeError"
    assert rec["outputs"] == {}


class Snapshot:
    def __init__(self, decisions):
        self.decisions = decisions


class Backend:
    def __init__(self, decisions):
        self.decisions = decisions

    def query(self, query):
        return [Snapshot(self.decisions)]


def test_export_writes_nothing_when_a_decision_cannot_be_exported(tmp_path):
    out = tmp_path / "new" / "decisions.jsonl"
    failed = Decision(outputs=[], error="timeout", error_type="TimeoutError")
    assert export_jsonl(Backend([Decision(), failed]), out, query=object(),
                        result_output="band") == 2
    assert out.stat().st_mode & 0o777 == 0o600
    assert out.parent.stat().st_mode & 0o777 == 0o700
    bad = tmp_path / "bad.jsonl"
    with pytest.raises(KeyError):
        export_jsonl(Backend([Decision(), Decision(outputs=[{"name": "other", "value": 1}])]), bad,
                     query=object(), result_output="band")
    assert not bad.exists()


def test_result_output_is_the_answer_drift_and_datasets_read():
    from briefcase.datasets.core import extract_output
    from briefcase.drift.baseline import _text

    rec = snapshot_record(Decision(outputs=[{"name": "content", "value": "debug trace"},
                                            {"name": "band", "value": "approved"}]), result_output="band")
    assert _text(rec) == "'approved'"  # the repr, as a captured record has it
    assert extract_output(rec)[0] == "approved"
    for value in ("1", "None", "True", "(1, 2)", 0.25, {"p": 1}):
        rec = snapshot_record(Decision(outputs=[{"name": "band", "value": value}]), result_output="band")
        assert extract_output(rec) == (value, True)


def test_every_missing_parent_directory_is_private(tmp_path):
    out = tmp_path / "a" / "b" / "decisions.jsonl"
    export_jsonl(Backend([Decision()]), out, query=object())
    assert [oct(d.stat().st_mode & 0o777) for d in (tmp_path / "a", tmp_path / "a" / "b")] == ["0o700", "0o700"]


def test_a_non_finite_duration_is_written_as_null(tmp_path):
    out = tmp_path / "d.jsonl"
    export_jsonl(Backend([Decision(execution_time_ms=float("nan"))]), out, query=object())
    assert json.loads(out.read_text())["execution_time_ms"] is None
