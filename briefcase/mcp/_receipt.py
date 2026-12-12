"""Project hosted GET responses onto the documented read-only MCP contract."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict

from briefcase.correlation.receipts import _ID, _identifier, _schema, _shape

Row = Dict[str, Any]


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("Inconsistent receipt")


def _fields(raw: Any, ids: str = "", **rules: str) -> Row:
    _require(isinstance(raw, dict))
    fields = {**dict.fromkeys(ids.split(), "id"), **rules}
    row = {key: raw[key] for key in fields if key in raw}
    _shape(row, fields)
    for key, rule in fields.items():
        if rule == "instant":
            value = row[key]
            _require(isinstance(value, str))
            parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
            _require(parsed.isoformat(timespec="milliseconds") + "Z" == value)
    return row


def _coverage(row: Row) -> None:
    _require((row["source"], row["coverage"]) in (
        ("immutable_object", "complete_object"), ("engine_receipt", "report_only")))


def _approval(raw: Any, product: Row, current: bool) -> Row:
    approval = _fields(raw, "approver", approved_at="instant", report_sha256="digest")
    event = _fields(raw.get("event"), **_schema()["base"])
    _require(event["kind"] == "approval")
    _require(all(event[k] == product[k] for k in ("workflow_id", "step_id")))
    if product["attempt_id"] is not None:
        _require(event["attempt_id"] == product["attempt_id"])
    items = raw["event"].get("evidence")
    _require(isinstance(items, list) and 1 <= len(items) <= 32)
    projected = [_fields(item, **_schema()["evidence"]) for item in items]
    for item in projected:
        _coverage(item)
    by_id = {item["receipt_id"]: item for item in projected}
    _require(len(by_id) == len(items) and product["receipt_id"] in by_id)
    selected = by_id[product["receipt_id"]]
    keys = selected.keys() if current else ("attempt_id", "artifact_ref", "artifact_revision", "sha256")
    _require(all(selected[k] == product[k] for k in keys))
    event.update(_fields(dict(raw["event"], evidence=projected), **_schema()["kinds"]["approval"]))
    _require(event["report_sha256"] == approval["report_sha256"])
    return dict(approval, event=event)


def _fact(raw: Any, product: Row) -> Row:
    fact = _fields(raw, "observation_id source revision status", verified_at="instant", sha256="digest?")
    _require(fact["revision"] == product["artifact_revision"])
    status = fact["status"]
    if status in ("verified", "digest_mismatch"):
        _require("sha256" in fact and (status == "verified") == (fact["sha256"] == product["sha256"]))
    else:
        _require(status in ("unknown", "unavailable") and "sha256" not in fact)
    return fact


def project_receipt(requested: str, raw: Dict[str, Any]) -> Dict[str, Any]:
    """Ignore unknown fields at every level. A lookup never observes live availability."""
    base = _fields(raw, "receipt_id workflow_id step_id")
    _require(base["receipt_id"] == _identifier(requested))
    base.update(current_availability="unknown", producer_status="unknown")
    if "kind" in raw:
        _require(raw["kind"] == "acknowledgement" and "artifact_ref" not in raw)
        return dict(base, **_fields(raw, "kind handoff_id attempt_id recipient", acknowledged_at="instant"))

    row = _fields(raw, tracker_refs="ids", **_schema()["evidence"])
    row.update(base)
    _coverage(row)
    engine = _fields(raw.get("engine_receipt"), "source revision", verified_at="instant")
    _require(engine["source"] == "hosted_engine")
    row["engine_receipt"] = engine
    _require("producer_report" in raw)
    producer = raw["producer_report"]
    row["producer_report"] = None
    if producer is not None:
        _require(isinstance(producer, dict))
        attempt = producer.get("attempt_id")
        if isinstance(attempt, str) and _ID.fullmatch(attempt):
            _require(attempt == row["attempt_id"])
            report = _fields(producer, "source revision attempt_id", reported_at="instant")
            _require(report["revision"] == engine["revision"])
            row.update(producer_report=report, producer_status="reported")

    for key in ("artifact_verification", "last_verified_artifact"):
        _require(key in raw)
        row[key] = None if raw[key] is None else _fact(raw[key], row)
    latest, previous = row["artifact_verification"], row["last_verified_artifact"]
    verified = latest is not None and latest["status"] == "verified"
    _require(verified == (row["source"] == "immutable_object"))
    _require(previous is None or (latest is not None and previous["status"] == "verified"))
    _require(not verified or latest == previous)
    if latest and previous and not verified:
        _require(latest["observation_id"] != previous["observation_id"])
    _require("approval" in raw and "previous_approval" in raw)
    _require(raw["approval"] is None or raw["previous_approval"] is None)
    for key in ("approval", "previous_approval"):
        row[key] = None if raw[key] is None else _approval(raw[key], row, key == "approval")
    # Even an unusable attempt ID must not hide a known actor conflict.
    # Never project an invalid report just to perform this comparison.
    if producer is not None:
        actor = producer.get("source")
        for fact in (latest, previous):
            if fact:
                _require(fact["source"] != actor)
        for approval in (row["approval"], row["previous_approval"]):
            if approval:
                _require(approval["approver"] != actor)
    return row
