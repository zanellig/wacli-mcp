"""The wacli command line: what each command takes, what it prints, and how it is run.

wacli's flags and JSON field names stay in this module, except a message's fields, which `wacli_messages` reads.
Callers use one method per command.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

import anyio
from anyio.abc import ByteReceiveStream, Process

from wacli_mcp.local_time import day_start
from wacli_mcp.settings import Settings
from wacli_mcp.wacli_errors import WacliError, explain
from wacli_mcp.wacli_messages import Message, message_from

_STDERR_TAIL_BYTES = 4_000
_DEFAULT_MAX_STDOUT_BYTES = 32 * 1024 * 1024
# Keeps wacli from opening a console window per call when the server runs under a GUI client.
_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0

_UNTIL_STDIN_CLOSES = Path(__file__).with_name("until_stdin_closes.py")
# Longer than the wrapper's own grace period, so it can finish stopping wacli.
_STOP_SECONDS = 5
# The events of `wacli sync --follow` after which its store has, or may no longer have, every message.
_CAUGHT_UP = "offline_sync_completed"
_CONNECTION_LOST = frozenset({"disconnected", "stream_replaced", "stale"})
# How long a send waits for a store that another wacli process holds without taking sends, and how often it tries.
_LOCKED_SEND_SECONDS = 15
_LOCK_RETRY_SECONDS = 1
# The Windows error for a program made for another kind of processor, which has no errno of its own.
_ERROR_EXE_MACHINE_TYPE_MISMATCH = 216
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


@dataclass(frozen=True)
class MessagePage:
    messages: list[Message]
    # Older or further matches were left out by `limit`.
    more_available: bool = False
    # When wacli last synced the store these messages came from, if it says.
    last_sync_at: str | None = None


@dataclass(frozen=True)
class SentMessage:
    # The JID WhatsApp delivered to. It can differ from the requested one, such as a LID for a phone number.
    delivered_to: str | None
    # Everything wacli reported about the send, including any warning.
    report: Any


@dataclass(frozen=True)
class DownloadedMedia:
    """An attachment as wacli saved it: `path` is where wacli says the file is."""

    path: Path
    media_type: str
    mime_type: str


def inner_timeout(outer: float) -> float:
    """The `--timeout` passed to wacli: shorter than ours, so wacli gives up first and reports why.

    For sends delegated to `wacli sync --follow`, this also bounds how long the send may wait
    in the daemon's queue, so it cannot go out after this server has reported a timeout.
    """
    return max(1.0, outer - min(10.0, outer * 0.2))


def _failure_envelope(stderr: str) -> str:
    """The JSON envelope a failed command prints on stderr, after any warnings, or all of `stderr` if it has none."""
    _, start, rest = stderr.rpartition('{"success":')
    return start + rest


def _is_no_program(error: OSError) -> bool:
    """Whether the system refused to run the file because it isn't a program for this computer."""
    return error.errno == errno.ENOEXEC or getattr(error, "winerror", None) == _ERROR_EXE_MACHINE_TYPE_MISMATCH


def _event(line: str) -> tuple[str, dict[str, Any]]:
    """The name and data of one line that `--events` printed. The name is empty for any other output."""
    try:
        event = json.loads(line)
        return event["event"], event.get("data") or {}
    except (ValueError, TypeError, KeyError):
        return "", {}


async def _lines(stream: ByteReceiveStream) -> AsyncIterator[str]:
    pending = b""
    async for chunk in stream:
        *lines, pending = (pending + chunk).split(b"\n")
        for line in lines:
            yield line.decode("utf-8", errors="replace")
    if pending:
        yield pending.decode("utf-8", errors="replace")


def _object(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise WacliError("wacli did not print the JSON object this command returns")
    return data


def _objects(data: Any) -> list[dict[str, Any]]:
    # wacli is written in Go, which prints an empty list as `null`.
    if data is None:
        return []
    if not isinstance(data, list):
        raise WacliError("wacli did not print the JSON list this command returns")
    return [_object(item) for item in data]


def _message_page(data: Any) -> MessagePage:
    page = _object(data)
    return MessagePage(
        messages=[message_from(raw) for raw in _objects(page.get("messages"))],
        more_available=bool(_object(page.get("page") or {}).get("has_more")),
        last_sync_at=_object(page.get("source") or {}).get("last_sync_at"),
    )


def _option(flag: str, value: str | None) -> list[str]:
    return [] if value is None else [flag, value]


def _period(after: str | None, before: str | None) -> list[str]:
    """The flags for a period. A date is the start of that day on this computer; wacli would read it as UTC.

    wacli leaves out the second of `--after` itself, so a date starts one second earlier to have the whole day.
    """
    flags: list[str] = []
    for flag, time, earlier in (("--after", after, timedelta(seconds=1)), ("--before", before, timedelta())):
        if time and _DATE.fullmatch(time):
            # Not a date this computer can place, such as 2026-13-45: wacli reads it or says what is wrong.
            with contextlib.suppress(ValueError, OverflowError, OSError):
                time = (day_start(date.fromisoformat(time)) - earlier).isoformat()
        flags += _option(flag, time)
    return flags


def _real_store_path(store: str) -> str:
    """The store folder wacli picks for `store`, with links then resolved.

    wacli cleans the path as text first (Go's `filepath.Abs` drops `x/..` without following `x`), so
    this does the same with `abspath` before `realpath` follows links. In the other order,
    `link/../store` would name a different folder than the one wacli opens.
    """
    return os.path.realpath(os.path.abspath(store))


@dataclass
class Wacli:
    """Runs wacli commands, without a shell. A method raises `WacliError` when its command fails.

    Reads return what the store has. `follow` is what brings new messages into it.

    `command` is the argv prefix used to start wacli, for example `["wacli"]`.
    Tests replace it with a fake executable.
    """

    settings: Settings
    command: Sequence[str] = ()
    max_stdout_bytes: int = _DEFAULT_MAX_STDOUT_BYTES
    # Sends go out in the order they were asked for.
    _send_lock: anyio.Lock = field(default_factory=anyio.Lock)

    def __post_init__(self) -> None:
        if not self.command:
            self.command = (self.settings.wacli_path,)

    async def doctor(self) -> dict[str, Any]:
        """wacli's report on its own health: the linked account, the store and the connection."""
        report = _object(await self._run(["doctor"]))
        # doctor reports a store it can't read here, and succeeds.
        if store_error := report.get("store_error"):
            report["store_error"] = str(explain("doctor", store_error))
        return report

    async def store_dir(self) -> str:
        """The store folder wacli uses right now, which `WACLI_STORE_DIR` or a default account can select.

        Returned as the real path, with links resolved and the case kept, so it can be passed back as
        `store` and can key a cache. Case is kept because Windows folders can be case-sensitive, so
        `Team` and `team` may be different stores.
        """
        if self.settings.store and not self.settings.account:
            return _real_store_path(self.settings.store)
        store = (await self.doctor()).get("store_dir")
        if not isinstance(store, str) or not store:
            raise WacliError("wacli did not report its store folder")
        return _real_store_path(store)

    async def follow(self, on_current: Callable[[bool], None]) -> NoReturn:
        """Receive messages into the store as they arrive, until cancelled. It returns only by raising.

        Calls `on_current(True)` once the store has every message WhatsApp held for it, and
        `on_current(False)` when the connection drops and it may fall behind. wacli reconnects by itself.

        One process at a time can do this for a store; for a second one the error has `store_locked` set.
        Meanwhile wacli hands every send, from any process, to the one that follows.
        """
        args = ["sync", "--follow", "--events", "--presence-mode", "quiet", "--stale-threshold", "1m"]
        # `--timeout` does not apply to sync.
        wacli = [*self.command, *self._global_args(read_only=False, timeout=None, store=None), *args]
        failure = output = ""
        try:
            process = await anyio.open_process(
                [sys.executable, "-I", str(_UNTIL_STDIN_CLOSES), *wacli],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                creationflags=_CREATION_FLAGS,
            )
        except OSError as exc:
            raise WacliError(f"could not start wacli ({self.command[0]!r}): {exc}") from exc
        async with process:
            assert process.stdin is not None and process.stderr is not None
            try:
                async for line in _lines(process.stderr):
                    name, data = _event(line)
                    if name == _CAUGHT_UP:
                        on_current(True)
                    elif name in _CONNECTION_LOST:
                        on_current(False)
                    elif name == "error":
                        failure = str(data.get("message"))
                    elif name == "logged_out":
                        # wacli reports this as a success and exits.
                        failure = "WhatsApp session was revoked"
                    elif not name:
                        output = f"{output}{line}\n"[-_STDERR_TAIL_BYTES:]
                returncode = await process.wait()
            finally:
                # Leaving the block kills only the wrapper, so let it stop wacli first.
                with anyio.move_on_after(_STOP_SECONDS, shield=True):
                    await process.stdin.aclose()
                    await process.wait()
        raise explain("sync", failure or f"wacli exited with code {returncode}: {output.strip() or 'no output'}")

    async def synced_by_another_process(self) -> bool | None:
        """Whether the wacli process that holds the store has caught up with WhatsApp. `None` if no process holds it."""
        report = await self.doctor()
        if not report.get("lock_held"):
            return None
        last_sync = _object(report.get("store") or {}).get("last_sync_at")
        if not last_sync:
            return False
        try:
            # wacli writes this file when it takes the lock, and records a sync in whole seconds.
            locked_at = int(Path(report["store_dir"], "LOCK").stat().st_mtime)
        except OSError:
            return False
        return datetime.fromisoformat(last_sync).timestamp() >= locked_at

    async def list_chats(self, *, query: str | None, unread_only: bool, limit: int) -> list[dict[str, Any]]:
        """Chats as wacli describes them, most recently active first."""
        args = ["chats", "list", "--limit", str(limit), *_option("--query", query)]
        if unread_only:
            args.append("--unread")
        return _objects(await self._run(args))

    async def search_contacts(self, query: str, *, limit: int) -> list[dict[str, Any]]:
        """Contacts as wacli describes them."""
        # `--` keeps a query that starts with "-" from being read as a flag.
        return _objects(await self._run(["contacts", "search", "--limit", str(limit), "--", query]))

    async def list_messages(
        self,
        chat: str,
        *,
        limit: int,
        before: str | None,
        after: str | None,
        from_them_only: bool,
        store: str | None = None,
    ) -> MessagePage:
        """A chat's messages, newest first. `store` reads that store folder instead of the configured one.

        `before` with the last message's timestamp continues the page. WhatsApp times are whole seconds, so a page
        has more than `limit` messages when the last one shares its second with others: `before` would skip those.
        """
        args = ["messages", "list", "--chat", chat, *_period(after, before)]
        if from_them_only:
            args.append("--from-them")
        asked = limit + 1
        while True:
            page = _message_page(await self._run([*args, "--limit", str(asked)], store=store))
            for end, message in enumerate(page.messages[limit:], start=limit):
                if message.timestamp != page.messages[limit - 1].timestamp:
                    return replace(page, messages=page.messages[:end], more_available=True)
            if not page.more_available:
                return page
            asked *= 2

    async def search_messages(
        self, query: str, *, chat: str | None, sender: str | None, after: str | None, before: str | None, limit: int
    ) -> MessagePage:
        """Messages whose text matches `query`, in one chat or in all of them."""
        args = ["messages", "search", "--limit", str(limit), *_option("--chat", chat), *_option("--from", sender)]
        args += [*_period(after, before), "--", query]
        return _message_page(await self._run(args))

    async def message_context(self, chat: str, message_id: str, *, before: int, after: int) -> MessagePage:
        """One message with up to `before` messages before it and `after` messages after it."""
        args = ["messages", "context", "--chat", chat, "--id", message_id]
        args += ["--before", str(before), "--after", str(after)]
        # Unlike the other two, this command prints a bare list.
        return MessagePage([message_from(raw) for raw in _objects(await self._run(args))])

    async def chat_name(self, chat_jid: str) -> str | None:
        """The chat's name, empty if it has none, or `None` when wacli can't show this chat, for any reason."""
        try:
            chat = _object(await self._run(["chats", "show", "--jid", chat_jid]))
        except WacliError:
            return None
        return str(chat.get("name") or "")

    async def send_text(self, chat_jid: str, text: str, *, reply_to_message_id: str | None) -> SentMessage:
        """Send a text message. After a `WacliError` it may still have gone out, unless `nothing_sent` is set."""
        args = ["send", "text", "--to", chat_jid, "--message", text, *_option("--reply-to", reply_to_message_id)]
        if not self.settings.link_previews:
            args.append("--no-preview")
        async with self._send_lock:
            report = await self._send(args)
        # The message is out by now, so a report in an unexpected form must not become an error.
        return SentMessage(delivered_to=report.get("to") if isinstance(report, dict) else None, report=report)

    async def _send(self, args: Sequence[str]) -> Any:
        """Run a send, again for as long as the store is locked: a sync that is starting takes sends in a moment."""
        give_up_at = anyio.current_time() + _LOCKED_SEND_SECONDS
        while True:
            try:
                return await self._run(args, read_only=False)
            except WacliError as exc:
                if not exc.store_locked or anyio.current_time() >= give_up_at:
                    raise
            await anyio.sleep(_LOCK_RETRY_SECONDS)

    async def download_media(self, chat_jid: str, message_id: str, *, folder: Path, store: str) -> DownloadedMedia:
        """Save one message's attachment in `folder`. The error says why when there is nothing to download."""
        args = ["media", "download", "--chat", chat_jid, "--id", message_id, "--output", str(folder)]
        data = _object(await self._run(args, store=store))
        path = data.get("path")
        if not isinstance(path, str):
            raise WacliError("wacli did not say where it saved the file")
        return DownloadedMedia(
            path=Path(path),
            media_type=str(data.get("media_type") or ""),
            mime_type=str(data.get("mime_type") or ""),
        )

    def _global_args(self, *, read_only: bool, timeout: float | None, store: str | None) -> list[str]:
        args = ["--json"]
        if read_only:
            args.append("--read-only")
        if timeout is not None:
            args += ["--timeout", f"{timeout:.0f}s"]
        if store:
            # A store folder selects the account completely; wacli refuses `--store` with `--account`.
            args += ["--store", store]
        else:
            if self.settings.account:
                args += ["--account", self.settings.account]
            if self.settings.store:
                args += ["--store", self.settings.store]
        return args

    async def _run(self, args: Sequence[str], *, read_only: bool = True, store: str | None = None) -> Any:
        """Run `wacli <global flags> <args>` and return the envelope's `data`.

        `store` pins the command to one store folder, instead of the account and store settings.

        Raises:
            WacliError: on a timeout, oversized or non-JSON output, or `success: false`.
        """
        limit = self.settings.command_timeout_seconds
        argv = [
            *self.command,
            *self._global_args(read_only=read_only, timeout=inner_timeout(limit), store=store),
            *args,
        ]
        returncode, stdout_bytes, stderr_bytes = await self._execute(argv, limit)

        stdout = stdout_bytes.decode("utf-8", errors="replace").strip()
        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
        try:
            # wacli prints a result on stdout and a failure on stderr.
            envelope = json.loads(stdout or _failure_envelope(stderr))
        except json.JSONDecodeError:
            detail = stderr or stdout[-_STDERR_TAIL_BYTES:] or "no output"
            raise WacliError(f"wacli exited with code {returncode}: {detail}") from None
        if not isinstance(envelope, dict) or "success" not in envelope:
            raise WacliError("wacli returned JSON without the expected success/data/error envelope")
        if not envelope["success"]:
            raise explain(" ".join(args[:2]), str(envelope.get("error") or f"wacli exited with code {returncode}"))
        return envelope.get("data")

    async def _execute(self, argv: list[str], limit: float) -> tuple[int | None, bytes, bytes]:
        """Run argv, keeping at most `max_stdout_bytes` of stdout and the tail of stderr."""
        stdout = bytearray()
        stderr_tail = bytearray()
        overflow = False

        async def read_stdout(process: Process, stream: ByteReceiveStream) -> None:
            nonlocal overflow
            async for chunk in stream:
                if len(stdout) + len(chunk) > self.max_stdout_bytes:
                    overflow = True
                    with contextlib.suppress(ProcessLookupError):  # it may have exited already
                        process.kill()
                    return
                stdout.extend(chunk)

        async def read_stderr(stream: ByteReceiveStream) -> None:
            async for chunk in stream:
                stderr_tail.extend(chunk)
                del stderr_tail[:-_STDERR_TAIL_BYTES]

        try:
            with anyio.fail_after(limit):
                # On timeout or cancellation, leaving this block kills and reaps the process.
                async with await self._start(argv) as process:
                    assert process.stdout is not None and process.stderr is not None
                    async with anyio.create_task_group() as tg:
                        tg.start_soon(read_stdout, process, process.stdout)
                        tg.start_soon(read_stderr, process.stderr)
                    returncode = await process.wait()
        except TimeoutError as exc:
            raise WacliError(f"wacli timed out after {limit:g}s") from exc
        except (OSError, ExceptionGroup) as exc:
            # An error in one of the two readers comes out of the task group as a group.
            if isinstance(exc, ExceptionGroup) and exc.split(OSError)[1]:
                raise
            cause = exc.exceptions[0] if isinstance(exc, ExceptionGroup) else exc
            raise WacliError(f"lost contact with wacli while it was running: {cause}") from exc
        if overflow:
            raise WacliError(
                f"wacli printed more than {self.max_stdout_bytes} bytes; narrow the query or lower `limit`"
            )
        return returncode, bytes(stdout), bytes(stderr_tail)

    async def _start(self, argv: list[str]) -> Process:
        """Start wacli.

        An error doesn't prove that it never ran: asyncio starts the process first and connects its pipes after.
        """
        try:
            return await anyio.open_process(
                argv,
                # The MCP server speaks JSON-RPC on stdin; wacli must never read it.
                stdin=subprocess.DEVNULL,
                creationflags=_CREATION_FLAGS,
            )
        except FileNotFoundError as exc:
            raise WacliError(
                f"wacli was not found ({self.command[0]!r}). Ask the user to install wacli, or to set "
                "WACLI_MCP_WACLI_PATH to its path.",
                nothing_sent=True,
            ) from exc
        except OSError as exc:
            raise WacliError(
                f"could not start wacli ({self.command[0]!r}): {exc}", nothing_sent=_is_no_program(exc)
            ) from exc
