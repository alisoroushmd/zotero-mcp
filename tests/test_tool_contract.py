"""What an MCP client sees: flagged failures, structured results, honest hints."""

from __future__ import annotations

import json
from importlib.metadata import version

import pytest
from fastmcp import Client

from zotero_mcp import capabilities, server
from zotero_mcp.tool_contract import parameter_docs

OVERWRITES_A_LOCAL_FILE = {"insert_citations", "write_cited_document", "export_knowledge_graph"}


async def _call(name, arguments=None):
    async with Client(server.mcp) as client:
        return await client.call_tool(name, arguments or {}, raise_on_error=False)


async def test_every_tool_is_titled_described_and_known_to_server_status():
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
        assert client.initialize_result.serverInfo.version == version("zotero-mcp-plus")
    for tool in tools:
        assert tool.title and tool.annotations
        for name, schema in tool.inputSchema.get("properties", {}).items():
            assert schema.get("description"), f"{tool.name}.{name}"
    hints = {t.name: t.annotations for t in tools}
    for name in OVERWRITES_A_LOCAL_FILE:
        assert hints[name].destructiveHint and not hints[name].readOnlyHint
    assert set(hints) == set(capabilities.TOOL_MODES)


async def test_failure_is_flagged_and_keeps_its_json(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("no credentials")

    monkeypatch.setattr(server, "_read_local_or_web", broken)
    result = await _call("search_items", {"query": "x"})
    assert result.is_error is True
    assert json.loads(result.content[0].text) == {
        "error": "unavailable",
        "message": "no credentials",
    }


@pytest.mark.parametrize("response_format", ["json", "markdown"])
async def test_result_is_an_object_not_escaped_json(monkeypatch, response_format):
    monkeypatch.setattr(server, "_read_local_or_web", lambda *a, **k: [{"key": "ABCD2345"}])
    result = await _call("search_items", {"query": "x", "response_format": response_format})
    assert result.is_error is False
    if response_format == "json":
        assert result.structured_content["items"] == [{"key": "ABCD2345"}]
    else:
        assert "ABCD2345" in result.structured_content["result"]


def test_parameter_docs_joins_wrapped_lines():
    doc = "Do it.\n\n    Args:\n        a: one\n            two: three\n        b: four\n\n    Returns:\n        x"
    assert parameter_docs(doc) == {"a": "one two: three", "b": "four"}
