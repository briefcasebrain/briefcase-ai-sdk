"""DecisionSnapshot.to_dict and exporting stored decisions as JSONL records."""

import json

from briefcase import DecisionSnapshot, Input, ModelParameters, Output
from briefcase._native import init_with_config, is_initialized
from briefcase.drift import baseline as bl
from briefcase.storage import SqliteBackend
from briefcase.storage.export import export_jsonl, snapshot_record


def _decision(i, band="high"):
    return (DecisionSnapshot("score_customer")
            .add_input(Input("features", {"tenure_months": 12 + i, "segment": "retail"}, "json"))
            .add_output(Output("band", band, "string"))
            .add_output(Output("probability", 0.25, "float"))
            .with_model_parameters(ModelParameters("logreg-v2"))
            .with_execution_time(1.5)
            .add_tag("fold", "5"))


def test_to_dict_carries_every_field():
    d = _decision(0).to_dict()
    assert d["function_name"] == "score_customer"
    assert d["inputs"][0]["value"] == {"tenure_months": 12, "segment": "retail"}
    assert d["outputs"][0]["value"] == "high"
    assert d["model_parameters"]["model_name"] == "logreg-v2"
    assert d["tags"] == {"fold": "5"}
    assert d["metadata"]["snapshot_id"]
    json.dumps(d)  # plain JSON types only


def test_getters_for_id_timestamp_and_error():
    d = _decision(0).with_error("boom", "ValueError")
    assert d.snapshot_id == d.to_dict()["metadata"]["snapshot_id"]
    assert d.timestamp == d.to_dict()["metadata"]["timestamp"]
    assert (d.error, d.error_type) == ("boom", "ValueError")
    assert _decision(1).error is None


def test_snapshot_record_is_a_capture_shaped_record():
    rec = snapshot_record(_decision(0), result_output="band")
    assert rec["schema_version"] == "1.2"
    assert rec["decision_type"] == rec["function_name"] == "score_customer"
    assert rec["inputs"] == {"features": {"tenure_months": 12, "segment": "retail"}}
    assert rec["outputs"] == {"result": "'high'"} and rec["named_outputs"]["band"] == "high"
    assert rec["status"] == "ok" and rec["execution_time_ms"] == 1.5
    assert rec["model_parameters"]["model_name"] == "logreg-v2"
    assert snapshot_record(_decision(0).with_error("x", None))["status"] == "error"


def test_export_jsonl_feeds_drift_baselines(tmp_path):
    if not is_initialized():
        init_with_config(2)
    backend = SqliteBackend(str(tmp_path / "d.db"))
    for i in range(40):
        backend.save_decision(_decision(i, band="high" if i % 2 else "low"))
    out = tmp_path / "decisions.jsonl"
    assert export_jsonl(backend, out, result_output="band") == 40
    records = [json.loads(line) for line in out.read_text().splitlines()]
    assert len(records) == 40 and len({r["decision_id"] for r in records}) == 40
    profile = bl.build_profile(records, "exported")
    assert profile["categories"]["n"] == 40
