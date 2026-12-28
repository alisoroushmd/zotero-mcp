"""What MCP clients see: flagged failures, structured results, parameter docs.

Tool functions return JSON or markdown text, which keeps them easy to call and
test. Sent as is, a failure would look like a successful result, and clients that
prefer structured content would receive JSON escaped inside a JSON string.
"""

from __future__ import annotations

import inspect
import json
import re
from copy import deepcopy
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import ToolResult

_ARGS_RE = re.compile(r"^Args:[ \t]*\n(?P<body>(?:[ \t]+\S.*(?:\n|$)|[ \t]*\n)+)", re.MULTILINE)
_ENTRY_RE = re.compile(r"(?P<name>\w+)\s*:\s*(?P<text>.*)")
_ACRONYMS = {"pdf": "PDF", "ssl": "SSL"}


def parameter_docs(docstring: str | None) -> dict[str, str]:
    """Return the entries of a docstring's ``Args:`` section."""
    match = _ARGS_RE.search(inspect.cleandoc(docstring or ""))
    if match is None:
        return {}
    lines = [line for line in match["body"].splitlines() if line.strip()]
    margin = len(lines[0]) - len(lines[0].lstrip())
    entries: dict[str, str] = {}
    name = ""
    for line in lines:
        entry = _ENTRY_RE.fullmatch(line.strip())
        if entry and len(line) - len(line.lstrip()) == margin:
            name = entry["name"]
            entries[name] = entry["text"].strip()
        elif name:
            entries[name] = f"{entries[name]} {line.strip()}".strip()
    return entries


def _title(name: str) -> str:
    return " ".join(_ACRONYMS.get(word, word.capitalize()) for word in name.split("_"))


def _structured(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except ValueError:  # markdown or BibTeX
        return {"result": text}
    return value if isinstance(value, dict) else {"result": value}


class ToolContract(Middleware):
    """Apply this module's rules to every tool listing and call."""

    async def on_list_tools(self, context, call_next):
        described = []
        for tool in await call_next(context):
            parameters = deepcopy(tool.parameters)
            docs = parameter_docs(getattr(getattr(tool, "fn", None), "__doc__", None))
            for name, schema in parameters.get("properties", {}).items():
                if name in docs:
                    schema.setdefault("description", docs[name])
            described.append(
                tool.model_copy(
                    update={
                        "title": tool.title or _title(tool.name),
                        "parameters": parameters,
                        "output_schema": {"type": "object"},
                    }
                )
            )
        return described

    async def on_call_tool(self, context, call_next):
        result = await call_next(context)
        text = result.content[0].text
        structured = _structured(text)
        if structured.get("error"):
            raise ToolError(text)
        return ToolResult(content=result.content, structured_content=structured)
