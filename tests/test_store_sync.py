"""How the message store stays current: the server's background sync, and what a read says when it isn't."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

import anyio
import pytest
from mcp.client import Client

from wacli_mcp import store_sync, wacli
from wacli_mcp.settings import Settings
from wacli_mcp.store_sync import StoreSync
from wacli_mcp.wacli import Wacli
from wacli_mcp.wacli_errors import WacliError

from support import JID, Calls, make_server, text_of

pytestmark = pytest.mark.anyio


async def call(client: Client, tool: str, **arguments: Any) -> dict[str, Any]:
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, text_of(result)
    return json.loads(text_of(result))


def syncs(log: list[list[str]]) -> list[list[str]]:
    return [argv for argv in log if "sync" in argv]


async def test_one_sync_keeps_every_read_current(calls: Calls) -> None:
    async with Client(make_server(sync=True, account="work")) as client:
        first = await call(client, "list_messages", chat=JID)
        second = await call(client, "list_chats")
        status = await call(client, "whatsapp_status")
    for payload in (first, second):
        assert "sync_warning" not in payload
    # In a store that is current, the time of the last catch-up would only look like old data.
    assert "store_last_sync_at" not in first["result"]
    assert status["sync"] == {"enabled": True, "current": True, "error": None}
    (argv,) = syncs(calls())
    assert "--follow" in argv and "quiet" in argv and "--read-only" not in argv
    assert argv[argv.index("--account") + 1] == "work"


async def test_a_long_catch_up_does_not_hold_up_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_WACLI_SYNC_EVENTS", "connected")
    monkeypatch.setattr(store_sync, "_PATIENCE_SECONDS", 0.5)
    payload: dict[str, Any] = {}
    async with Client(make_server(sync=True)) as client:
        started = anyio.current_time()
        for _ in range(3):
            payload = await call(client, "list_messages", chat=JID)
        assert anyio.current_time() - started < 8
    assert "still receiving" in payload["sync_warning"]
    assert payload["result"]["messages"] and payload["result"]["store_last_sync_at"]


async def test_a_contact_search_never_waits_for_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_WACLI_SYNC_EVENTS", "connected")
    monkeypatch.setattr(store_sync, "_PATIENCE_SECONDS", 600)
    async with Client(make_server(sync=True)) as client:
        with anyio.fail_after(8):
            assert (await call(client, "search_contacts", query="Ada"))["result"][0]["jid"] == JID


@pytest.mark.parametrize(
    ("setting", "value", "reason"),
    [
        ("FAIL", "sync: sync storage limit reached: messages is 5, limit is 5", "messages is 5, limit is 5"),
        ("FAIL", "sync: could not reconnect after 5m0s: context deadline exceeded", "could not reach WhatsApp"),
        ("SYNC_EVENTS", "connected,logged_out", "not linked to a WhatsApp account"),
    ],
)
async def test_a_failed_sync_is_reported_not_fatal(
    monkeypatch: pytest.MonkeyPatch, setting: str, value: str, reason: str
) -> None:
    monkeypatch.setenv(f"FAKE_WACLI_{setting}", value)
    async with Client(make_server(sync=True)) as client:
        payload = await call(client, "list_chats")
        status = await call(client, "whatsapp_status")
    assert "not receiving new messages" in payload["sync_warning"] and reason in payload["sync_warning"]
    assert payload["result"][0]["jid"] == JID
    assert reason in status["sync"]["error"]


@pytest.mark.parametrize(("caught_up", "current"), [(timedelta(seconds=5), True), (timedelta(hours=-9), False)])
async def test_another_sessions_sync_is_used(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, calls: Calls, caught_up: timedelta, current: bool
) -> None:
    lock = tmp_path / "LOCK"
    lock.touch()
    locked_at = datetime.fromtimestamp(lock.stat().st_mtime, UTC)
    monkeypatch.setenv("FAKE_WACLI_LOCKED_STORE", str(tmp_path))
    monkeypatch.setenv("FAKE_WACLI_LAST_SYNC_AT", (locked_at + caught_up).strftime("%Y-%m-%dT%H:%M:%SZ"))
    monkeypatch.setattr(store_sync, "_PATIENCE_SECONDS", 3)
    async with Client(make_server(sync=True)) as client:
        payload = await call(client, "list_chats")
    assert ("sync_warning" not in payload) is current
    assert syncs(calls()) == []


async def test_a_sync_can_be_turned_off(monkeypatch: pytest.MonkeyPatch, calls: Calls) -> None:
    async with Client(make_server(sync=False)) as client:
        payload = await call(client, "list_messages", chat=JID)
        status = await call(client, "whatsapp_status")
    assert "sync_warning" not in payload and payload["result"]["store_last_sync_at"]
    assert status["sync"] == {"enabled": False}
    assert syncs(calls()) == []


@pytest.mark.parametrize("name", ["WACLI_MCP_SYNC", "WACLI_MCP_SYNC_BEFORE_READ"])
def test_the_old_name_still_turns_the_sync_off(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv("SYNC", "false")
    assert Settings().sync is True
    monkeypatch.setenv(name, "false")
    assert Settings().sync is False


class ScriptedWacli(Wacli):
    """A wacli whose store is held by another process as often as `others` says, and then free to follow."""

    def __init__(self, others: list[bool]) -> None:
        super().__init__(Settings())
        self.others = others
        self.following = anyio.Event()
        self.report: Callable[[bool], None] = lambda _: None

    async def synced_by_another_process(self) -> bool | None:
        return self.others.pop(0) if self.others else None

    async def follow(self, on_current: Callable[[bool], None]) -> NoReturn:
        self.report = on_current
        self.following.set()
        await anyio.sleep_forever()
        raise AssertionError


async def test_this_session_takes_over_when_the_other_one_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_sync, "_WATCH_SECONDS", 0)
    scripted = ScriptedWacli(others=[True, True])
    async with StoreSync(scripted, enabled=True).running():
        with anyio.fail_after(5):
            await scripted.following.wait()


async def test_a_read_waits_for_a_dropped_connection_to_come_back() -> None:
    scripted = ScriptedWacli(others=[])
    sync = StoreSync(scripted, enabled=True)
    async with sync.running(), anyio.create_task_group() as tasks:
        await scripted.following.wait()
        scripted.report(True)
        await sync.catch_up()
        assert sync.current and sync.warning() is None

        scripted.report(False)
        assert not sync.current and sync.warning()

        async def reconnect() -> None:
            await anyio.sleep(0.2)
            scripted.report(True)

        tasks.start_soon(reconnect)
        await sync.catch_up()
        assert sync.current


async def test_a_send_waits_for_a_store_that_is_locked_for_a_moment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wacli, "_LOCK_RETRY_SECONDS", 0.1)
    fake = Path(__file__).with_name("fake_wacli.py")
    sender = Wacli(Settings(), command=(sys.executable, str(fake)))
    monkeypatch.setenv("FAKE_WACLI_FAIL", "send text: store is locked (another wacli is running?): store locked")
    async with anyio.create_task_group() as tasks:

        async def unlock() -> None:
            await anyio.sleep(1)
            monkeypatch.delenv("FAKE_WACLI_FAIL")

        tasks.start_soon(unlock)
        sent = await sender.send_text(JID, "hi", reply_to_message_id=None)
        assert sent.delivered_to == JID


async def test_a_crashed_sync_shows_what_wacli_printed() -> None:
    crashing = Wacli(Settings(), command=(sys.executable, "-c", "import sys; sys.exit('panic: out of memory')"))
    with pytest.raises(WacliError) as failure:
        await crashing.follow(lambda _: None)
    assert str(failure.value) == "wacli exited with code 1: panic: out of memory"


def test_the_command_stops_when_stdin_closes() -> None:
    """Killing the server closes the pipe, which must stop wacli: it would keep the store locked."""
    script = Path(wacli.__file__).with_name("until_stdin_closes.py")
    command = [sys.executable, "-c", "import os, time; print(os.getpid(), flush=True); time.sleep(600)"]
    with subprocess.Popen(
        [sys.executable, "-I", str(script), *command], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as wrapper:
        assert wrapper.stdin is not None and wrapper.stdout is not None
        assert int(wrapper.stdout.readline()) != os.getpid()
        assert wrapper.poll() is None
        wrapper.stdin.close()
        # The wrapper returns only once the command has.
        assert wrapper.wait(10) != 0
