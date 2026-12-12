"""Exercise installed servers over stdio, including the legacy guide path."""
import hashlib
from importlib.metadata import version
import sys

import pytest

mcp = pytest.importorskip("mcp")


@pytest.mark.asyncio
async def test_review_receipt_stdio():
    from mcp.client.stdio import StdioServerParameters, stdio_client

    params = StdioServerParameters(command=sys.executable, args=["-m", "briefcase.mcp"])
    async with stdio_client(params) as (reader, writer):
        async with mcp.ClientSession(reader, writer) as client:
            caps = (await client.initialize()).capabilities
            guide = await client.call_tool("how_to", {"topic": "review-receipt"})
            text = guide.content[0].text
            assert text.startswith("## review-receipt\n") and text.count("## ") == 1
            assert "get_execution_receipt" in text and "previous_approval" in text
            assert "get_execution_receipt" in {t.name for t in (await client.list_tools()).tools}
            extension = "io.modelcontextprotocol/skills"
            if version("mcp") != "2.3.0":
                assert extension not in (getattr(caps, "extensions", None) or {})
                return
    async with mcp.Client(params) as host:
        caps = host.server_capabilities
        client = host.session
        from mcp_types import Request
        from pydantic import TypeAdapter

        async def send(method, **fields):
            return await client.send_request(Request[dict, str](method=method, params=fields), TypeAdapter(dict))

        assert extension in caps.extensions
        listing = await send("skills/list")
        skill, = listing["skills"]
        uri = "skill://review-receipt/SKILL.md"
        single = await send("skills/get", uri=uri)
        assert skill == single["skill"] and skill["uri"] == uri
        for reply in (listing, single):
            assert reply["resultType"] == "complete" and reply["cacheScope"] == "public"
            assert reply["ttlMs"] == 300000
        manifest, = skill["resources"]
        body = (await client.read_resource(uri)).contents[0].text.encode()
        assert text.strip().encode() in body
        assert manifest["uri"] == uri and len(body) == manifest["size"]

        def matches(data):
            return manifest["digest"] == "sha256:" + hashlib.sha256(data).hexdigest()

        assert matches(body) and not matches(body + b"x")
        with pytest.raises(mcp.MCPError):
            await send("skills/get", uri="skill://other/SKILL.md")
