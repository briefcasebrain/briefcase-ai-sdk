"""Stored ``DecisionSnapshot`` objects as decision records (JSONL).

The records have the shape ``@briefcase.capture`` writes (schema 1.2), so the
drift, dataset and replay commands read them like captured records.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional, Union

SCHEMA_VERSION = "1.2"


def snapshot_record(decision: Any, *, result_output: Optional[str] = None) -> Dict[str, Any]:
    """One decision as a schema-1.2 record. ``inputs`` and ``outputs`` map each
    name to its value; ``result_output`` names the output also copied to
    ``outputs["result"]``, which drift baselines read as the answer."""
    d = decision.to_dict()
    meta = d.get("metadata") or {}
    outputs = {o["name"]: o.get("value") for o in d.get("outputs") or []}
    if result_output is not None:
        if result_output not in outputs:
            raise KeyError(f"decision {meta.get('snapshot_id')} has no output named {result_output!r}; "
                           f"it has {sorted(outputs)}")
        outputs["result"] = outputs[result_output]
    started = meta.get("timestamp")
    ms = d.get("execution_time_ms")
    record: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "decision_id": meta.get("snapshot_id"),
        "decision_type": d.get("function_name"),
        "function_name": d.get("function_name"),
        "inputs": {i["name"]: i.get("value") for i in d.get("inputs") or []},
        "outputs": outputs,
        "started_at": started,
        "execution_time_ms": ms,
        "status": "error" if d.get("error") else "ok",
        "error": d.get("error"),
        "tags": d.get("tags") or {},
    }
    if started and isinstance(ms, (int, float)):
        try:
            begin = datetime.fromisoformat(started.replace("Z", "+00:00"))
            record["ended_at"] = (begin + timedelta(milliseconds=ms)).isoformat()
        except ValueError:
            pass
    if d.get("module_name"):
        record["module_name"] = d["module_name"]
    if d.get("model_parameters"):
        record["model_parameters"] = d["model_parameters"]
    return record


def export_jsonl(backend: Any, path: Union[str, "os.PathLike[str]"], query: Any = None, *,
                 result_output: Optional[str] = None) -> int:
    """Write every decision ``backend.query(query)`` returns to ``path``, one
    record per line, and return how many were written. ``query`` defaults to
    all snapshots."""
    if query is None:
        from briefcase._native import SnapshotQuery
        query = SnapshotQuery()
    count = 0
    with Path(path).open("w", encoding="utf-8") as fh:
        for snapshot in backend.query(query):
            for decision in snapshot.decisions:
                fh.write(json.dumps(snapshot_record(decision, result_output=result_output),
                                    ensure_ascii=False, sort_keys=True) + "\n")
                count += 1
    return count
