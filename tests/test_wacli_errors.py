"""What the agent reads when wacli fails. The failure texts are the real ones, from wacli 0.26.1."""

from __future__ import annotations

import asyncio
import errno
import json
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.client import Client

from wacli_mcp import wacli
from wacli_mcp.settings import Settings
from wacli_mcp.wacli import Wacli

from support import FAKE_WACLI, JID, Calls, get_media, items_of, make_server, text_of

pytestmark = pytest.mark.anyio

DIAL = (
    "failed to dial whatsapp web websocket: failed to WebSocket dial: failed to send handshake request: "
    'Get "https://web.whatsapp.com/ws/chat": dial tcp: lookup web.whatsapp.com: no such host'
)
LOCKED = "store is locked (another wacli is running?): store locked: resource temporarily unavailable (pid=1)"


async def failing(monkeypatch: pytest.MonkeyPatch, failure: str, tool: str, arguments: dict[str, Any]) -> str:
    """The error `tool` shows while a wacli command fails. `failure` is "<command>: <what wacli prints>"."""
    monkeypatch.setenv("FAKE_WACLI_FAIL", failure)
    async with Client(make_server()) as client:
        result = await client.call_tool(tool, arguments)
    assert result.is_error
    return text_of(result)


@pytest.mark.parametrize(
    ("printed", "shown"),
    [
        ("not authenticated; run `wacli auth`", "not linked to a WhatsApp account. Ask the user"),
        (
            "stat /home/ada/.wacli/wacli.db: no such file or directory",
            "in /home/ada/.wacli: no such file or directory. ",
        ),
        (
            r"GetFileAttributesEx C:\wacli\wacli.db: The system cannot find the path specified.",
            r"in C:\wacli: The system cannot find the path specified. Ask",
        ),
        ("open read-only sqlite: database is locked", "is busy. Try again"),
        ("open read-only sqlite: file is not a database", "can't read its message store: file is not a database. "),
        ("context deadline exceeded", "ran out of time"),
        ('no local exact name match for "Ada"; supply a number or JID', 'No chat or contact is named exactly "Ada". '),
        ('invalid phone number "123": must be 7-15 digits', "The chat or sender is not one wacli can look up"),
        ("recipient is required", "The chat or sender is not one wacli can look up"),
        ('failed to parse device from JID: strconv.Atoi: parsing "y": invalid syntax', "The chat or sender is not one"),
        (
            'unsupported time format "2026-12-01T10:00" (use RFC3339 or YYYY-MM-DD)',
            '"2026-12-01T10:00" is not a time wacli can read. Use a date like',
        ),
        # Clear already, so passed on as wacli wrote it.
        ('ambiguous local name "Sam": Sam (1@g.us), Sam (2@lid); supply an explicit JID', "Sam (1@g.us), Sam (2@lid)"),
        # Another command's missing row is not a missing message.
        ("sql: no rows in result set", "sql: no rows in result set"),
        # A name inside the text doesn't select the message for it.
        ('ambiguous local name "store is locked": A (1@g.us), B (2@g.us); supply', 'ambiguous local name "store is'),
    ],
)
async def test_a_failed_read_says_what_to_do(monkeypatch: pytest.MonkeyPatch, printed: str, shown: str) -> None:
    text = await failing(monkeypatch, f"messages list: {printed}", "list_messages", {"chat": JID})
    assert shown in text


async def test_an_unknown_message_id_is_named_as_the_problem() -> None:
    async with Client(make_server()) as client:
        result = await client.call_tool("get_message_context", {"chat": JID, "message_id": "NOPE"})
    assert result.is_error
    assert text_of(result).endswith("No message with this id in this chat. Check the chat and id with list_messages.")


@pytest.mark.parametrize(
    ("printed", "shown"),
    [
        ("sql: no rows in result set", "No message with this id in this chat."),
        ("message has no downloadable media metadata (run `wacli sync` first)", "This message has no attachment"),
        ("download failed with status code 403", "WhatsApp's servers no longer have this file."),
        (
            'Get "https://mmg.whatsapp.net/v/x.enc?hash=secret": dial tcp: no such host',
            "wacli could not reach WhatsApp",
        ),
        ("media too large (200 bytes); maximum download size is 100 bytes", "media too large (200 bytes)"),
    ],
)
async def test_a_failed_download_says_why(monkeypatch: pytest.MonkeyPatch, printed: str, shown: str) -> None:
    monkeypatch.setenv("FAKE_WACLI_FAIL", f"media download: {printed}")
    error = items_of(await get_media(["PHOTO1"]))["PHOTO1"]["error"]
    assert error.startswith(shown)
    assert "secret" not in error


@pytest.mark.parametrize(
    "printed",
    [
        "not authenticated; run `wacli auth`",
        LOCKED,
        DIAL,
        "read-only mode: command would intentionally modify WhatsApp or the local store",
        "request timed out in the send queue before dispatch; it was not sent",
        "send spacing exceeded request timeout before dispatch; it was not sent",
        "recipient is not on WhatsApp: no LID found for 15551234567@s.whatsapp.net from server",
        "send text to the linked account itself is not supported: WhatsApp can acknowledge self-messages",
        f"quoted message MSG9 not found in local store for chat {JID}; run `wacli sync` first",
        "cannot quote message MSG9: stored message was deleted",
        "--reply-to-sender is required because the stored group message has no sender",
    ],
)
async def test_a_send_that_never_started_can_be_repeated(monkeypatch: pytest.MonkeyPatch, printed: str) -> None:
    monkeypatch.setattr(wacli, "_LOCKED_SEND_SECONDS", 0)
    text = await failing(monkeypatch, f"send text: {printed}", "send_text", {"to": JID, "text": "hi"})
    assert text.endswith(". Nothing was sent.")
    assert printed not in text


@pytest.mark.parametrize(
    "printed",
    [
        "context deadline exceeded",
        "send timed out after 45s",
        "timed out waiting for message send response",
        # The first attempt may have gone out before the connection dropped.
        f"info query timed out; reconnect failed: {DIAL}",
        "server returned error 479",
    ],
)
async def test_a_send_that_may_have_gone_out_must_be_checked(monkeypatch: pytest.MonkeyPatch, printed: str) -> None:
    text = await failing(monkeypatch, f"send text: {printed}", "send_text", {"to": JID, "text": "hi"})
    assert "Nothing was sent" not in text
    assert text.endswith("The send outcome may be unknown: check the chat with list_messages before retrying.")


async def test_a_missing_wacli_is_named_as_the_problem(tmp_path: Path) -> None:
    from wacli_mcp.server import build_server

    settings = Settings(wacli_path=str(tmp_path / "no-wacli"))
    async with Client(build_server(settings, Wacli(settings))) as client:
        text = text_of(await client.call_tool("send_text", {"to": JID, "text": "hi"}))
    assert "wacli was not found" in text and "WACLI_MCP_WACLI_PATH" in text
    assert text.endswith("Nothing was sent.")


async def test_a_wacli_that_is_not_found_is_not_started(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Windows also looks for a program next to Python, so it can start one that isn't on the path."""
    from wacli_mcp.server import build_server

    monkeypatch.setenv("PATH", str(tmp_path))
    settings = Settings(sync=False)
    wacli = Wacli(settings, command=("python.exe", str(FAKE_WACLI)))
    async with Client(build_server(settings, wacli)) as client:
        text = text_of(await client.call_tool("send_text", {"to": JID, "text": "hi"}))
    assert text.endswith("Nothing was sent.")
    assert calls() == []


async def test_a_wacli_that_cannot_start_must_be_checked(tmp_path: Path) -> None:
    """Python reports this like a failure after the start, so it proves nothing."""
    from wacli_mcp.server import build_server

    not_a_program = tmp_path / "wacli.exe"
    not_a_program.write_text("not a program")
    not_a_program.chmod(0o755)
    settings = Settings(wacli_path=str(not_a_program))
    async with Client(build_server(settings, Wacli(settings))) as client:
        text = text_of(await client.call_tool("send_text", {"to": JID, "text": "hi"}))
    assert "could not start wacli" in text
    assert text.endswith("check the chat with list_messages before retrying.")


async def test_losing_a_running_wacli_leaves_the_outcome_unknown(calls: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    """The message may be out by then, even if the system's error is the one for a missing file."""
    start = anyio.open_process

    async def start_and_lose(*args: Any, **options: Any) -> Any:
        process = await start(*args, **options)
        wait = process.wait

        async def lost() -> int:
            await wait()
            raise FileNotFoundError("gone")

        monkeypatch.setattr(process, "wait", lost)
        return process

    monkeypatch.setattr(anyio, "open_process", start_and_lose)
    async with Client(make_server()) as client:
        text = text_of(await client.call_tool("send_text", {"to": JID, "text": "hi"}))
    assert len(calls()) == 1
    assert "Nothing was sent" not in text
    assert text.endswith("check the chat with list_messages before retrying.")


@pytest.mark.parametrize("error", [OSError("pipe setup failed"), FileNotFoundError(errno.ENOENT, "pipe is gone")])
async def test_a_wacli_that_started_may_have_sent(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, error: OSError
) -> None:
    """asyncio starts the process first and connects its pipes after, so an error can come from a wacli that runs."""

    async def pipe_error(*_: Any) -> Any:
        with anyio.fail_after(20):
            while not calls():
                await anyio.sleep(0.05)
        raise error

    monkeypatch.setattr(asyncio.get_running_loop(), "connect_read_pipe", pipe_error)
    # Python 3.11 can wait forever for that process. The server's time limit then ends the wait.
    async with Client(make_server(command_timeout_seconds=10)) as client:
        text = text_of(await client.call_tool("send_text", {"to": JID, "text": "hi"}))
    assert len(calls()) == 1
    assert text.endswith("check the chat with list_messages before retrying.")


@pytest.mark.parametrize("error", [OSError("read failed"), anyio.BrokenResourceError(), anyio.ClosedResourceError()])
async def test_losing_the_output_leaves_the_outcome_unknown(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    start = anyio.open_process

    async def start_and_lose(*args: Any, **options: Any) -> Any:
        process = await start(*args, **options)
        assert process.stdout is not None
        receive = process.stdout.receive

        async def lost(max_bytes: int = 65536) -> bytes:
            assert b'"sent": true' in await receive(max_bytes)
            raise error

        monkeypatch.setattr(process.stdout, "receive", lost)
        return process

    monkeypatch.setattr(anyio, "open_process", start_and_lose)
    async with Client(make_server()) as client:
        text = text_of(await client.call_tool("send_text", {"to": JID, "text": "hi"}))
    assert len(calls()) == 1
    assert "lost contact with wacli" in text
    assert text.endswith("check the chat with list_messages before retrying.")


async def test_status_explains_a_store_it_cannot_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_WACLI_STORE_ERROR", "open read-only sqlite: file is not a database")
    async with Client(make_server()) as client:
        status = json.loads(text_of(await client.call_tool("whatsapp_status", {})))
    assert status["doctor"]["store_error"].startswith("wacli can't read its message store")


@pytest.mark.parametrize(
    ("tool", "arguments", "parameters"),
    [
        ("list_chats", {}, ["query"]),
        ("search_contacts", {}, ["query"]),
        ("list_messages", {"chat": JID}, ["chat", "before", "after"]),
        ("search_messages", {"query": "report"}, ["query", "chat", "sender", "before", "after"]),
        ("get_message_context", {"chat": JID, "message_id": "MSG1"}, ["chat", "message_id"]),
    ],
)
async def test_a_blank_value_does_not_widen_a_read(
    calls: Calls, tool: str, arguments: dict[str, Any], parameters: list[str]
) -> None:
    async with Client(make_server()) as client:
        for parameter in parameters:
            for blank in ("", "  "):
                result = await client.call_tool(tool, {**arguments, parameter: blank})
                assert result.is_error and parameter in text_of(result), (parameter, blank)
    assert calls() == []
