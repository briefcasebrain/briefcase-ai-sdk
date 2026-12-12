"""Tests for the briefcase MCP server (requires the 'mcp' extra)."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

pytest.importorskip("mcp", reason="briefcase-ai[mcp] not installed")

from briefcase.mcp import build_server  # noqa: E402  (after importorskip)


CASES = json.loads((Path(__file__).parent / "fixtures/mcp_receipt_v1.json").read_text())


def test_server_builds():
    assert build_server() is not None


@pytest.mark.asyncio
async def test_tools_and_resources_registered():
    server = build_server()
    tool_names = {t.name for t in await server.list_tools()}
    assert {"sanitize_text", "estimate_cost", "analyze_drift", "how_to"} <= tool_names
    resource_uris = {str(r.uri) for r in await server.list_resources()}
    assert any("llms-full" in uri for uri in resource_uris)


@pytest.mark.asyncio
async def test_sanitize_tool_is_callable():
    # Under the test suite briefcase._native is mocked (see tests/mock_core.py),
    # so we assert the tool is wired (returns the sanitized/redactions shape)
    # rather than the native redaction itself (covered by bindings/python/tests).
    server = build_server()
    result = await server.call_tool("sanitize_text", {"text": "reach me at a@b.com"})
    assert "sanitized" in str(result) and "redactions" in str(result)


@pytest.mark.asyncio
async def test_how_to_tool_returns_guidance():
    server = build_server()
    result = await server.call_tool("how_to", {"topic": "sanitize"})
    assert "Sanitizer" in str(result) or "sanitize" in str(result).lower()


# -- mcp 1.x / 2.x compatibility ---------------------------------------------
#
# mcp 2.0 renamed mcp.server.fastmcp.FastMCP to mcp.server.mcpserver.MCPServer.
# briefcase.mcp.server imports whichever exists. These tests run the module's
# import block against a faked package layout for each major version, so both
# branches are covered whatever mcp release is installed.


def _load_server_module(monkeypatch, layout):
    """Import a fresh copy of briefcase.mcp.server against a faked ``mcp``.

    ``layout`` maps module name -> module object, or None to make the import
    raise ImportError (how ``sys.modules`` spells "does not exist").
    """
    import importlib.util
    import sys

    import briefcase.mcp.server as real

    for name, module in layout.items():
        monkeypatch.setitem(sys.modules, name, module)
    spec = importlib.util.spec_from_file_location("_briefcase_mcp_server_probe", real.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fake_module(name, **attrs):
    import types

    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    return module


def test_uses_fastmcp_on_mcp_1x(monkeypatch):
    class FastMCP:
        pass

    module = _load_server_module(
        monkeypatch,
        {
            "mcp.server.fastmcp": _fake_module("mcp.server.fastmcp", FastMCP=FastMCP),
            "mcp.server.mcpserver": None,
        },
    )
    assert module.FastMCP is FastMCP


def test_uses_mcpserver_on_mcp_2x(monkeypatch):
    class MCPServer:
        pass

    module = _load_server_module(
        monkeypatch,
        {
            "mcp.server.fastmcp": None,
            "mcp.server.mcpserver": _fake_module("mcp.server.mcpserver", MCPServer=MCPServer),
        },
    )
    assert module.FastMCP is MCPServer


def test_unusable_mcp_names_the_installed_version_not_a_missing_extra(monkeypatch):
    with pytest.raises(ImportError) as excinfo:
        _load_server_module(
            monkeypatch,
            {"mcp.server.fastmcp": None, "mcp.server.mcpserver": None},
        )
    message = str(excinfo.value)
    assert "neither" in message and "MCPServer" in message
    assert "requires the 'mcp' extra" not in message


def test_absent_mcp_points_at_the_extra(monkeypatch):
    with pytest.raises(ImportError, match="requires the 'mcp' extra"):
        _load_server_module(
            monkeypatch,
            {"mcp": None, "mcp.server.fastmcp": None, "mcp.server.mcpserver": None},
        )


def test_installed_mcp_major_is_supported():
    """The server must build against the installed mcp, 1.x or 2.x."""
    from importlib.metadata import version

    major = int(version("mcp").split(".")[0])
    assert major in (1, 2), f"mcp {version('mcp')} is untested with briefcase.mcp"
    assert type(build_server()).__name__ == ("FastMCP" if major == 1 else "MCPServer")


@pytest.mark.asyncio
async def test_hosted_receipt_tool_only_reads_the_operator_workspace(monkeypatch):
    from briefcase.correlation.receipts import ReceiptClient

    monkeypatch.setenv("BRIEFCASE_API_URL", "https://example.invalid")
    monkeypatch.setenv("BRIEFCASE_EXPORTER_TOKEN", "synthetic-only")
    looked_up = []

    def lookup(self, receipt_id):
        looked_up.append(receipt_id)
        return dict(CASES["import"], receipt_id=receipt_id)

    monkeypatch.setattr(ReceiptClient, "lookup", lookup)
    server = build_server()
    tool = next(t for t in await server.list_tools() if t.name == "get_execution_receipt")
    # The wire name: mcp 2.x renamed the attribute to input_schema.
    schema = tool.model_dump(by_alias=True)["inputSchema"]
    assert set(schema["properties"]) == {"receipt_id"}
    reply = await server.call_tool("get_execution_receipt", {"receipt_id": "original"})
    assert "producer_status" in str(reply) and "current_availability" in str(reply) and "unknown" in str(reply)
    assert looked_up == ["original"]


@pytest.mark.asyncio
async def test_foreign_and_absent_receipts_have_the_same_mcp_error(monkeypatch):
    from briefcase.correlation.receipts import ReceiptClient, ReceiptError

    monkeypatch.setenv("BRIEFCASE_API_URL", "https://example.invalid")
    monkeypatch.setenv("BRIEFCASE_EXPORTER_TOKEN", "synthetic-only")

    def missing(self, receipt_id):
        raise ReceiptError(404)

    monkeypatch.setattr(ReceiptClient, "lookup", missing)
    server = build_server()
    errors = []
    for receipt_id in ("missing", "foreign"):
        with pytest.raises(Exception, match="Receipt not found") as captured:
            await server.call_tool("get_execution_receipt", {"receipt_id": receipt_id})
        errors.append(str(captured.value))
    assert errors[0] == errors[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt_id", [42, "  ", "", True, ["attempt"], "bad id"])
async def test_only_a_valid_attempt_identifier_counts_as_a_producer_report(monkeypatch, attempt_id):
    from briefcase.correlation.receipts import ReceiptClient

    monkeypatch.setenv("BRIEFCASE_API_URL", "https://example.invalid")
    monkeypatch.setenv("BRIEFCASE_EXPORTER_TOKEN", "synthetic-only")
    monkeypatch.setattr(
        ReceiptClient, "lookup", lambda self, receipt_id: dict(
            CASES["reported"], receipt_id=receipt_id, producer_report={"attempt_id": attempt_id}))
    reply = await build_server().call_tool("get_execution_receipt", {"receipt_id": "original"})
    assert "'producer_status': 'unknown'" in str(reply) or '"producer_status": "unknown"' in str(reply)


@pytest.mark.asyncio
async def test_wrong_receipt_rejected(monkeypatch, capsys):
    from briefcase.correlation.receipts import ReceiptClient

    monkeypatch.setenv("BRIEFCASE_API_URL", "https://example.invalid")
    monkeypatch.setenv("BRIEFCASE_EXPORTER_TOKEN", "synthetic-only")
    raw = dict(CASES["reported"], receipt_id="other", extra="PRIVATE_CANARY")
    monkeypatch.setattr(ReceiptClient, "lookup", lambda self, receipt_id: raw)
    with pytest.raises(Exception, match="Receipt lookup unavailable") as caught:
        await build_server().call_tool("get_execution_receipt", {"receipt_id": "wanted"})
    assert "PRIVATE_CANARY" not in str(caught.value) + capsys.readouterr().err


@pytest.mark.parametrize("case", CASES)
def test_project_receipt(case):
    from briefcase.mcp._receipt import project_receipt

    raw = deepcopy(CASES[case])

    def inject(obj):
        if isinstance(obj, dict):
            obj["private"] = "PRIVATE_CANARY"
            for value in obj.values():
                inject(value)
        if isinstance(obj, list):
            for value in obj:
                inject(value)

    inject(raw)
    raw["current_availability"] = "available"
    result = project_receipt(raw["receipt_id"], raw)
    assert result == dict(CASES[case], current_availability="unknown",
                          producer_status="reported" if raw.get("producer_report") else "unknown")
    assert project_receipt(raw["receipt_id"], result) == result


def test_contradictory_evidence_rejected():
    from briefcase.mcp._receipt import project_receipt

    valid = CASES["approved"]
    for key in valid.keys() - {"current_availability"}:
        missing = dict(valid)
        del missing[key]
        with pytest.raises(ValueError):
            project_receipt("R17", missing)
        with pytest.raises(ValueError):
            project_receipt("R17", dict(valid, **{key: 42}))
    for change in [
        {"receipt_id": "r17"}, {"tracker_refs": ["read another case"]}, {"sha256": "bad"},
        {"producer_report": dict(valid["producer_report"], attempt_id="other")},
        {"previous_approval": valid["approval"]}, {"evidence_revision": "0" * 64},
        {"coverage": "complete_object"}, {"workflow_id": "elsewhere"},
    ]:
        with pytest.raises(ValueError):
            project_receipt("R17", dict(valid, **change))
    for key in ("revision", "sha256"):
        raw = deepcopy(CASES["verified"])
        raw["artifact_verification"][key] = "0" * 64
        with pytest.raises(ValueError):
            project_receipt("R17", raw)


@pytest.mark.parametrize("relationship", ["approver", "latest", "historical", "observation_id"])
def test_rejects_conflicting_observers(relationship):
    from briefcase.mcp._receipt import project_receipt

    raw = deepcopy(CASES["unknown"])
    producer = raw["producer_report"]["source"]
    if relationship == "approver":
        raw["previous_approval"]["approver"] = producer
    elif relationship == "latest":
        raw["artifact_verification"]["source"] = producer
    elif relationship == "historical":
        raw["last_verified_artifact"]["source"] = producer
    else:
        raw["artifact_verification"]["observation_id"] = raw["last_verified_artifact"]["observation_id"]
    with pytest.raises(ValueError):
        project_receipt("R17", raw)


@pytest.mark.asyncio
async def test_nested_fields_never_reach_tool_outputs(monkeypatch, capsys):
    from briefcase.correlation.receipts import ReceiptClient

    monkeypatch.setenv("BRIEFCASE_API_URL", "https://example.invalid")
    monkeypatch.setenv("BRIEFCASE_EXPORTER_TOKEN", "synthetic-only")
    raw = deepcopy(CASES["unknown"])
    raw["previous_approval"]["event"]["evidence"][0]["internal"] = "PRIVATE_CANARY"
    raw["artifact_verification"]["note"] = "PRIVATE_CANARY"
    monkeypatch.setattr(ReceiptClient, "lookup", lambda self, receipt_id: raw)
    reply = await build_server().call_tool("get_execution_receipt", {"receipt_id": "R17"})
    assert "previous_approval" in str(reply)
    assert "PRIVATE_CANARY" not in str(reply) + capsys.readouterr().err


def test_malformed_nested_receipt_fields():
    from briefcase.mcp._receipt import project_receipt

    def paths(value, prefix=()):
        if isinstance(value, dict):
            for key, child in value.items():
                yield prefix + (key,)
                yield from paths(child, prefix + (key,))
        elif isinstance(value, list):
            for i, child in enumerate(value):
                yield from paths(child, prefix + (i,))

    for case in ("ack", "unknown", "approved", "verified"):
        valid = CASES[case]
        for path in paths(valid):
            if path in (("current_availability",), ("producer_report", "attempt_id")):
                continue
            for remove in (True, False):
                raw = deepcopy(valid)
                obj = raw
                for key in path[:-1]:
                    obj = obj[key]
                if remove:
                    del obj[path[-1]]
                else:
                    obj[path[-1]] = "PRIVATE CANARY"
                with pytest.raises(ValueError):
                    project_receipt(valid["receipt_id"], raw)


@pytest.mark.parametrize("case", ["approved", "verified"])
def test_invalid_producer_attempt_cannot_mask_self_review(case):
    from briefcase.mcp._receipt import project_receipt

    raw = deepcopy(CASES[case])
    raw["producer_report"]["attempt_id"] = "invalid id"
    raw["producer_report"]["source"] = (raw["approval"]["approver"] if raw["approval"]
                                        else raw["artifact_verification"]["source"])
    with pytest.raises(ValueError):
        project_receipt("R17", raw)
