"""Tests for the briefcase MCP server (requires the 'mcp' extra)."""

import pytest

pytest.importorskip("mcp", reason="briefcase-ai[mcp] not installed")

from briefcase.mcp import build_server  # noqa: E402  (after importorskip)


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
        return {"producer_report": None, "artifact_verification": {"verified": True}}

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
        ReceiptClient, "lookup", lambda self, receipt_id: {"producer_report": {"attempt_id": attempt_id}})
    reply = await build_server().call_tool("get_execution_receipt", {"receipt_id": "original"})
    assert "'producer_status': 'unknown'" in str(reply) or '"producer_status": "unknown"' in str(reply)
