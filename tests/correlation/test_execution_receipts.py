import asyncio
import json
from pathlib import Path

import pytest

from briefcase import capture
from briefcase.correlation import (
    ExecutionAttempt, PreparedEvent, ReceiptClient, briefcase_workflow, current_attempt, get_current_workflow,
)
from briefcase.correlation.receipts import _loads
from briefcase.exporters import MemoryExporter


ROOT = Path(__file__).resolve().parents[2]
WIRE = json.loads((ROOT / "tests/fixtures/workflow_events_v1.json").read_text())


def test_all_wire_kinds_and_two_runtime_schemas_agree():
    assert (ROOT / "js/auto/src/workflow_events_v1.json").read_bytes() == (
        ROOT / "briefcase/correlation/workflow_events_v1.json"
    ).read_bytes()
    for original in WIRE:
        assert PreparedEvent(json.dumps(original)).to_dict() == original


def test_prepare_retry_and_acknowledge_without_side_effects():
    first, second = [ExecutionAttempt.start("workflow", "step") for _ in range(2)]
    a, b = [attempt.artifact("report", "edition", b"same", kind="result") for attempt in (first, second)]
    assert a.to_dict()["sha256"] == b.to_dict()["sha256"]
    for key in ("event_id", "receipt_id", "attempt_id"):
        assert a.to_dict()[key] != b.to_dict()[key]
    assert PreparedEvent(a.payload) == a
    offer = first.offer("recipient")
    acknowledgement = ExecutionAttempt.acknowledge(PreparedEvent(offer.payload))
    assert acknowledgement.to_dict()["handoff_id"] == offer.to_dict()["handoff_id"]
    assert ExecutionAttempt.from_event(acknowledgement) == first
    with pytest.raises(ValueError):
        first.prepare("attempt", expected_generation=False)
    with pytest.raises(ValueError):
        first.prepare("attempt", expected_generation=0, producer="untrusted")
    with pytest.raises(ValueError):
        ExecutionAttempt.acknowledge(a)


def test_legacy_capture_async_context_and_cancellation(monkeypatch):
    from briefcase.correlation import workflow

    monkeypatch.setattr(workflow, "HAS_OTEL", False)
    exporter = MemoryExporter()

    @capture(exporter=exporter, async_capture=False)
    def decide():
        return "ok"

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def job(name, cancel):
            with briefcase_workflow(name, None, workflow_id=name) as wf:
                with wf.start_attempt("step").activate() as attempt:
                    if cancel:
                        started.set()
                        await release.wait()
                    else:
                        await started.wait()
                    assert current_attempt() is attempt
                    assert get_current_workflow() is wf
                    decide()
                    return attempt.attempt_id

        pending = asyncio.create_task(job("cancelled", True))
        selected = await job("selected", False)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert current_attempt() is None and get_current_workflow() is None
        return selected

    selected = asyncio.run(run())
    decide()
    records = exporter.records
    assert records[0]["attempt_id"] == selected and records[0]["workflow_id"] == "selected"
    assert records[0]["step_id"] == "step"
    assert "attempt_id" not in records[1] and "step_id" not in records[1]


@pytest.mark.parametrize("url", ["http://example.org", "https://test.invalid/path", "https://key@test.invalid"])
def test_receipt_client_refuses_unsafe_origin(url):
    with pytest.raises(ValueError):
        ReceiptClient(url, "token")


def test_authenticated_http_contract():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from briefcase.correlation import ReceiptError

    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            seen.append((self.command, self.path, self.headers.get("Authorization"), body))
            status, reply = 200, {"producer_report": None, "engine_receipt": {"receipt_id": "original"}}
            if self.path.endswith("missing") or self.path.endswith("foreign"):
                status, reply = 404, {}
            elif self.path.endswith("redirect"):
                status, reply = 302, {}
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            if status == 302:
                self.send_header("Location", "/credentials-must-stay-here")
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())

        do_POST = do_GET
        do_PUT = do_GET

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = ReceiptClient(f"http://127.0.0.1:{server.server_port}", "synthetic-test")
            event = ExecutionAttempt.start("one", "step").artifact("report", "r1", b"stored")
            client.put_object("report", "r1", b"stored")
            client.send(event)
            client.send(PreparedEvent(event.payload))
            assert seen[1] == seen[2]
            assert client.lookup("original")["producer_report"] is None
            client.verify("original")
            for key, status in [("foreign", 404), ("missing", 404), ("redirect", 302)]:
                with pytest.raises(ReceiptError) as err:
                    client.lookup(key)
                assert err.value.status == status
            with pytest.raises(ValueError):
                client.lookup("../secret")
        finally:
            server.shutdown()
            thread.join()
    assert len(seen) == 8
    assert seen[0] == ("PUT", "/v1/evidence-objects/report/r1", "Bearer synthetic-test", b"stored")
    assert seen[1][:3] == ("POST", "/v1/workflow-events", "Bearer synthetic-test")
    assert seen[3][:3] == ("GET", "/v1/execution-receipts/original", "Bearer synthetic-test")
    assert seen[4][:3] == ("POST", "/v1/execution-receipts/original/verify", "Bearer synthetic-test")


def test_approval_binds_inspected_bytes_and_their_evidence():
    import hashlib

    original = next(row for row in WIRE if row["kind"] == "approval")
    manifest = {k: original[k] for k in ("version", "selection_event_id", "evidence")}
    attempt = ExecutionAttempt.from_event(PreparedEvent(json.dumps(original)))
    for numeric_token in ("1.0000000000000001", "1e0", "1.0", "2"):
        raw = json.dumps(manifest).replace('"version": 1', '"version": ' + numeric_token).encode()
        with pytest.raises(ValueError):
            attempt.approve_report("report", "edition-B", raw, expected_generation=3)
    nested = dict(manifest, evidence=[dict(manifest["evidence"][0], version=1.0)])
    with pytest.raises(ValueError, match="Unknown workflow event field"):
        attempt.approve_report("report", "edition-B", json.dumps(nested).encode(), expected_generation=3)
    for encoding in ("utf-16", "utf-32"):
        with pytest.raises(ValueError):
            attempt.approve_report("report", "edition-B", json.dumps(manifest).encode(encoding), expected_generation=3)
    bom = json.dumps(manifest).encode("utf-8-sig")
    approval = attempt.approve_report("report", "edition-B", bom, expected_generation=3)
    assert approval.to_dict()["report_sha256"] == hashlib.sha256(bom).hexdigest()
    for indent in (None, 2):
        raw = json.dumps(manifest, indent=indent).encode()
        event = attempt.approve_report("report", "edition-B", raw, expected_generation=3).to_dict()
        assert event["report_sha256"] == hashlib.sha256(raw).hexdigest()
        assert event["evidence"] == manifest["evidence"] and event["selection_event_id"] == "event-selection"
    with pytest.raises(ValueError):
        attempt.approve_report("report", "edition-B", b'{"version":1}', expected_generation=3)
    for constant in ("NaN", "Infinity", "-Infinity"):
        raw = json.dumps(manifest)[:-1].encode() + b', "score": ' + constant.encode() + b"}"
        with pytest.raises(ValueError):
            attempt.approve_report("report", "edition-B", raw, expected_generation=3)


def test_foreign_serialization_retains_wire_order_whitespace_and_exact_integers():
    foreign_payload = json.dumps(WIRE[0], indent=2) + "\n"
    assert PreparedEvent(foreign_payload).payload.encode() == foreign_payload.encode()
    invalid = foreign_payload.replace('"expected_generation": 1', '"expected_generation": 9007199254740990.5')
    with pytest.raises(ValueError):
        PreparedEvent(invalid)


@pytest.mark.parametrize("body", [
    b'{"value":NaN}', b'{"value":-Infinity}', b'{"producer_report":{"attempt_id":"\xff"}}',
])
def test_malformed_service_reply_is_rejected(body):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with pytest.raises(ValueError):
                ReceiptClient(f"http://127.0.0.1:{server.server_port}", "synthetic-test").lookup("original")
        finally:
            server.shutdown()
            thread.join()


JSON_CASES = json.loads((Path(__file__).parents[1] / "fixtures/receipt_json_v1.json").read_text())


def _serve(body):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.parametrize("case", JSON_CASES, ids=lambda case: case["name"])
def test_shared_json_cases(case):
    data = bytes.fromhex(case["hex"])
    row = next(r for r in WIRE if r["kind"] == "approval")
    attempt = ExecutionAttempt.from_event(PreparedEvent(json.dumps(row)))
    if case["surface"] == "report":
        run = lambda: attempt.approve_report("report", "edition-B", data, expected_generation=3)  # noqa: E731
    elif case["surface"] == "event":
        run = lambda: PreparedEvent(data.decode("utf-8"))  # noqa: E731
    else:
        server = _serve(data)
        try:
            client = ReceiptClient(f"http://127.0.0.1:{server.server_port}", "synthetic-test")
            run = lambda: client.lookup("original")  # noqa: E731
            if case["accept"]:
                run()
            else:
                with pytest.raises(ValueError):
                    run()
        finally:
            server.shutdown()
            server.server_close()
        return
    if case["accept"]:
        run()
    else:
        with pytest.raises(ValueError):
            run()


def test_a_deep_array_under_the_size_limit_is_accepted():
    depth = 8000
    body = '{"producer_report":null,"score":' + ("[" * depth) + "0" + ("]" * depth) + "}"
    value = _loads(body.encode())
    node = value["score"]
    seen = 0
    while isinstance(node, list):
        node = node[0]
        seen += 1
    assert seen == depth and node == 0


def test_invalid_json_does_not_repeat_the_supplied_text():
    with pytest.raises(ValueError) as caught:
        _loads('{"id":"DEMO","n":NaN}')
    assert "DEMO" not in str(caught.value)


def test_a_long_integer_token_is_rejected_as_non_finite():
    with pytest.raises(ValueError, match="Expected finite JSON numbers"):
        _loads('{"value":' + ("9" * 5000) + "}")


def test_numbers_are_ascii_and_a_high_surrogate_escape_need_not_be_a_pair():
    with pytest.raises(ValueError):
        _loads('{"producer_report":null,"score":' + "\u0661" + "}")
    assert _loads('{"note":"\\ud800\\u0041"}')["note"] == "\ud800A"
