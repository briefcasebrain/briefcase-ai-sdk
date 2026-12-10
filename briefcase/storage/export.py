"""Stored ``DecisionSnapshot`` objects as decision records (JSONL).

The records follow the decision record schema 1.2. With ``result_output``,
``outputs`` is ``{"result": value}`` as ``@briefcase.capture`` writes it, so
``drift baseline`` and ``dataset from-records`` read that output as the answer.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional, Union

SCHEMA_VERSION = "1.2"
_FRACTION = re.compile(r"(\.\d{6})\d+")


def _parse_timestamp(value: Any) -> Optional[datetime]:
    """An RFC 3339 timestamp; fractions past microseconds are dropped, since
    Python before 3.11 rejects them."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(_FRACTION.sub(r"\1", value.replace("Z", "+00:00")))
    except ValueError:
        return None


def snapshot_record(decision: Any, *, result_output: Optional[str] = None) -> Dict[str, Any]:
    """One decision as a schema-1.2 record. ``inputs`` maps each input name to
    its value. ``outputs`` maps each output name to its value, or, with
    ``result_output``, is ``{"result": <that output>}`` and the named outputs
    move to ``named_outputs``. A decision that recorded an error and lacks
    that output is exported with empty ``outputs``."""
    d = decision.to_dict()
    meta = d.get("metadata") or {}
    outputs = {o["name"]: o.get("value") for o in d.get("outputs") or []}
    failed = d.get("error") is not None or bool(d.get("error_type"))
    named: Optional[Dict[str, Any]] = None
    if result_output is not None:
        if result_output not in outputs and not failed:
            raise KeyError(f"decision {meta.get('snapshot_id')} has no output named {result_output!r}; "
                           f"it has {sorted(outputs)}")
        named = outputs
        outputs = {"result": named[result_output]} if result_output in named else {}
    begin = _parse_timestamp(meta.get("timestamp"))
    started = begin.isoformat() if begin else meta.get("timestamp")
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
        "status": "error" if failed else "ok",
        "error": d.get("error"),
        "error_type": d.get("error_type"),
        "tags": d.get("tags") or {},
    }
    if begin and isinstance(ms, (int, float)):
        record["ended_at"] = (begin + timedelta(milliseconds=ms)).isoformat()
    if named is not None:
        record["named_outputs"] = named
    if d.get("module_name"):
        record["module_name"] = d["module_name"]
    if d.get("model_parameters"):
        record["model_parameters"] = d["model_parameters"]
    return record


def export_jsonl(backend: Any, path: Union[str, "os.PathLike[str]"], query: Any = None, *,
                 result_output: Optional[str] = None) -> int:
    """Write every decision ``backend.query(query)`` returns to ``path``, one
    record per line, and return how many were written. ``query`` defaults to
    all snapshots. The file is created with mode 0600 (parent directories
    too) and replaced only once every record has been built."""
    if query is None:
        from briefcase._native import SnapshotQuery
        query = SnapshotQuery()
    lines = [json.dumps(snapshot_record(decision, result_output=result_output), ensure_ascii=False,
                        sort_keys=True) + "\n"
             for snapshot in backend.query(query) for decision in snapshot.decisions]
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
        os.replace(tmp, target)
    except BaseException:
        os.unlink(tmp)
        raise
    return len(lines)
