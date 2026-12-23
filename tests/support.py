"""Helpers shared by the test modules: a server wired to the fake wacli, and a fake transcriber."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp.client import Client
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from wacli_mcp.settings import Settings
from wacli_mcp.transcription import Transcriber, Transcript
from wacli_mcp.wacli import Wacli

FAKE_WACLI = Path(__file__).with_name("fake_wacli.py")
JID = "15551234567@s.whatsapp.net"
Calls = Callable[[], list[list[str]]]


def make_server(
    *, max_stdout_bytes: int | None = None, transcriber: Transcriber | None = None, **overrides: Any
) -> MCPServer:
    """A server on the fake wacli. It doesn't sync unless given `sync=True`."""
    from wacli_mcp.server import build_server

    settings = Settings(**{"sync": False, **overrides})
    wacli = Wacli(settings, command=(sys.executable, str(FAKE_WACLI)))
    if max_stdout_bytes is not None:
        wacli.max_stdout_bytes = max_stdout_bytes
    return build_server(settings, wacli, transcriber)


def text_of(result: CallToolResult) -> str:
    block = result.content[0]
    assert isinstance(block, TextContent)
    return block.text


def items_of(result: CallToolResult) -> dict[str, dict[str, Any]]:
    """The items of a successful get_media result, by message id."""
    assert not result.is_error, text_of(result)
    return {item["id"]: item for item in json.loads(text_of(result))["items"]}


def downloads(log: list[list[str]]) -> list[list[str]]:
    """The `media download` calls in a fake wacli call log."""
    return [argv for argv in log if "download" in argv]


async def get_media(ids: list[str], *, transcriber: Transcriber | None = None, **arguments: Any) -> CallToolResult:
    """Call get_media on a fresh server for the test chat."""
    async with Client(make_server(transcriber=transcriber)) as client:
        return await client.call_tool("get_media", {"chat": JID, "message_ids": ids, **arguments})


@dataclass
class FakeTranscriber:
    """Records which files it was asked to transcribe. `fail` makes it raise for every file."""

    reason: str | None = None
    fail: str | None = None
    text: str = ""
    calls: list[Path] = field(default_factory=list)
    cache_tag: str = "fake-auto"

    def unavailable_reason(self) -> str | None:
        return self.reason

    def status(self) -> dict[str, Any]:
        return {"available": self.reason is None}

    def transcribe(self, path: Path) -> Transcript:
        self.calls.append(path)
        if self.fail:
            raise RuntimeError(self.fail)
        return Transcript(self.text or f"words from {path.stem}", "es", 12.5, "fake", "cpu")
