"""Static receipt guidance for MCP runtimes with tested extension support."""
from __future__ import annotations

import hashlib
from importlib.metadata import version
from typing import Any, Dict, Optional

from briefcase.mcp._guide import llms_full_text

_URI = "skill://review-receipt/SKILL.md"
_FRONT = {"name": "review-receipt", "description": "Interpret one hosted execution receipt without changing evidence."}


def review_skill_bytes() -> Optional[bytes]:
    sections = [s for s in llms_full_text().split("\n## ") if s.startswith("review-receipt\n")]
    if len(sections) != 1:
        return None
    header = "".join(f"{k}: {v}\n" for k, v in _FRONT.items())
    return ("---\n" + header + "---\n\n## " + sections[0].strip() + "\n").encode("utf-8")


def build_with_skills(server_type: Any) -> Any:
    if version("mcp") != "2.3.0":
        return server_type("briefcase")
    body = review_skill_bytes()
    if body is None:
        return server_type("briefcase")

    from mcp import MCPError
    from mcp.server.extension import Extension, MethodBinding
    from mcp.types import PaginatedRequestParams, RequestParams

    manifest = {"uri": _URI, "digest": "sha256:" + hashlib.sha256(body).hexdigest(), "size": len(body)}
    entry = {"uri": _URI, "frontmatter": _FRONT, "resources": [manifest]}
    cache = {"resultType": "complete", "cacheScope": "public", "ttlMs": 300000}

    class Lookup(RequestParams):
        uri: str

    async def listing(ctx: Any, params: Any) -> Dict[str, Any]:
        if params.cursor is not None:
            raise MCPError(-32602, "Invalid cursor")
        return dict(cache, skills=[entry])

    async def lookup(ctx: Any, params: Any) -> Dict[str, Any]:
        if params.uri != _URI:
            raise MCPError(-32602, "Unknown skill")
        return dict(cache, skill=entry)

    class ReceiptSkills(Extension):
        identifier = "io.modelcontextprotocol/skills"

        def methods(self) -> Any:
            return [MethodBinding("skills/list", PaginatedRequestParams, listing),
                    MethodBinding("skills/get", Lookup, lookup)]

    server = server_type("briefcase", extensions=[ReceiptSkills()])
    text = body.decode("utf-8")

    @server.resource(_URI, mime_type="text/markdown")
    def review_receipt() -> str:
        return text

    return server
