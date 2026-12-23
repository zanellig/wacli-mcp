"""The wacli command line: what each command takes, what it prints, and how it is run.

wacli's flags, JSON field names and error texts stay in this module. Callers use one method per command.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
from anyio.abc import ByteReceiveStream, Process

from wacli_mcp.settings import Settings

_STDERR_TAIL_BYTES = 4_000
_DEFAULT_MAX_STDOUT_BYTES = 32 * 1024 * 1024
# Keeps wacli from opening a console window per call when the server runs under a GUI client.
_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
# wacli's lock error reads "store is locked (another wacli is running?): store locked: ...".
_LOCKED_MARKERS = ("store is locked", "store locked")


class WacliError(Exception):
    """wacli failed, timed out, or printed something unexpected. The message is meant for the agent."""


@dataclass
class SyncState:
    """Outcome of the most recent pre-read sync attempt."""

    attempted_at: float | None = None
    ok: bool = False
    locked_by_other: bool = False
    error: str | None = None


@dataclass(frozen=True)
class Message:
    """One WhatsApp message. The fields with a default are empty for most messages."""

    id: str
    chat_jid: str
    chat_name: str
    sender_jid: str
    sender_name: str
    timestamp: str
    from_me: bool
    text: str
    media_type: str = ""
    media_caption: str = ""
    filename: str = ""
    reaction_emoji: str = ""
    reaction_to_id: str = ""
    forwarded: bool = False
    edited: bool = False
    deleted: bool = False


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
    """The JSON envelope a failed command prints last on stderr, or all of `stderr` if it has none.

    Warnings and sync progress come first, and wacli does not end its progress line.
    """
    _, start, rest = stderr.rpartition('{"success":')
    return start + rest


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


def _message(raw: dict[str, Any]) -> Message:
    """Keep the fields an agent needs and drop storage internals such as media paths."""
    return Message(
        id=raw.get("MsgID", ""),
        chat_jid=raw.get("ChatJID", ""),
        chat_name=raw.get("ChatName", ""),
        sender_jid=raw.get("SenderJID", ""),
        sender_name=raw.get("SenderName", ""),
        timestamp=raw.get("Timestamp", ""),
        from_me=raw.get("FromMe", False),
        text=raw.get("DisplayText") or raw.get("Text") or "",
        media_type=raw.get("MediaType", ""),
        media_caption=raw.get("MediaCaption", ""),
        filename=raw.get("Filename", ""),
        reaction_emoji=raw.get("ReactionEmoji", ""),
        reaction_to_id=raw.get("ReactionToID", ""),
        forwarded=raw.get("IsForwarded", False),
        edited=raw.get("Edited", False),
        deleted=raw.get("Revoked", False) or raw.get("DeletedForMe", False),
    )


def _message_page(data: Any) -> MessagePage:
    page = _object(data)
    return MessagePage(
        messages=[_message(raw) for raw in _objects(page.get("messages"))],
        more_available=bool(_object(page.get("page") or {}).get("has_more")),
        last_sync_at=_object(page.get("source") or {}).get("last_sync_at"),
    )


def _option(flag: str, value: str | None) -> list[str]:
    return [flag, value] if value else []


def _explain_download_error(error: str) -> str:
    lowered = error.lower()
    if "no rows in result set" in lowered:
        return "No message with this id in this chat. Check the chat and id with list_messages."
    if "no downloadable media" in lowered:
        return "This message has no attachment that wacli can download."
    if any(code in lowered for code in ("403", "404", "410")):
        return (
            f"{error}. WhatsApp's servers no longer have this file. `wacli media download --retry-on-phone` "
            "can ask your phone to upload it again."
        )
    return error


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

    Reads of chats, messages and contacts first pull new messages when the store may be stale;
    `sync_state` says how that went.

    `command` is the argv prefix used to start wacli, for example `["wacli"]`.
    Tests replace it with a fake executable.
    """

    settings: Settings
    command: Sequence[str] = ()
    max_stdout_bytes: int = _DEFAULT_MAX_STDOUT_BYTES
    sync_state: SyncState = field(default_factory=SyncState)
    # Serializes commands that take wacli's store lock (sync and send), so this
    # server never races itself for the lock.
    _write_lock: anyio.Lock = field(default_factory=anyio.Lock)

    def __post_init__(self) -> None:
        if not self.command:
            self.command = (self.settings.wacli_path,)

    async def doctor(self) -> dict[str, Any]:
        """wacli's report on its own health: the linked account, the store and the connection."""
        return _object(await self._run(["doctor"]))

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

    async def list_chats(self, *, query: str | None, unread_only: bool, limit: int) -> list[dict[str, Any]]:
        """Chats as wacli describes them, most recently active first."""
        args = ["chats", "list", "--limit", str(limit), *_option("--query", query)]
        if unread_only:
            args.append("--unread")
        return _objects(await self._read(args))

    async def search_contacts(self, query: str, *, limit: int) -> list[dict[str, Any]]:
        """Contacts as wacli describes them."""
        # `--` keeps a query that starts with "-" from being read as a flag.
        return _objects(await self._read(["contacts", "search", "--limit", str(limit), "--", query]))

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
        """A chat's messages, newest first. `store` reads that store folder instead of the configured one."""
        args = ["messages", "list", "--chat", chat, "--limit", str(limit)]
        args += [*_option("--before", before), *_option("--after", after)]
        if from_them_only:
            args.append("--from-them")
        return _message_page(await self._read(args, store=store))

    async def search_messages(
        self, query: str, *, chat: str | None, sender: str | None, after: str | None, before: str | None, limit: int
    ) -> MessagePage:
        """Messages whose text matches `query`, in one chat or in all of them."""
        args = ["messages", "search", "--limit", str(limit), *_option("--chat", chat), *_option("--from", sender)]
        args += [*_option("--after", after), *_option("--before", before), "--", query]
        return _message_page(await self._read(args))

    async def message_context(self, chat: str, message_id: str, *, before: int, after: int) -> MessagePage:
        """One message with up to `before` messages before it and `after` messages after it."""
        args = ["messages", "context", "--chat", chat, "--id", message_id]
        args += ["--before", str(before), "--after", str(after)]
        # Unlike the other two, this command prints a bare list.
        return MessagePage([_message(raw) for raw in _objects(await self._read(args))])

    async def chat_name(self, chat_jid: str) -> str | None:
        """The chat's name, empty if it has none, or `None` when wacli can't show this chat, for any reason."""
        try:
            chat = _object(await self._run(["chats", "show", "--jid", chat_jid]))
        except WacliError:
            return None
        return str(chat.get("name") or "")

    async def send_text(self, chat_jid: str, text: str, *, reply_to_message_id: str | None) -> SentMessage:
        """Send a text message. After a `WacliError` the message may still have gone out."""
        args = ["send", "text", "--to", chat_jid, "--message", text, *_option("--reply-to", reply_to_message_id)]
        if not self.settings.link_previews:
            args.append("--no-preview")
        async with self._write_lock:
            report = await self._run(args, read_only=False)
        # The message is out by now, so a report in an unexpected form must not become an error.
        return SentMessage(delivered_to=report.get("to") if isinstance(report, dict) else None, report=report)

    async def download_media(self, chat_jid: str, message_id: str, *, folder: Path, store: str) -> DownloadedMedia:
        """Save one message's attachment in `folder`. The error says why when there is nothing to download."""
        args = ["media", "download", "--chat", chat_jid, "--id", message_id, "--output", str(folder)]
        try:
            data = _object(await self._run(args, store=store))
        except WacliError as exc:
            raise WacliError(_explain_download_error(str(exc))) from exc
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

    async def _run(
        self,
        args: Sequence[str],
        *,
        read_only: bool = True,
        timeout: float | None = None,
        pass_timeout: bool = True,
        store: str | None = None,
    ) -> Any:
        """Run `wacli <global flags> <args>` and return the envelope's `data`.

        `store` pins the command to one store folder, instead of the account and store settings.

        Raises:
            WacliError: on a timeout, oversized or non-JSON output, or `success: false`.
        """
        limit = timeout if timeout is not None else self.settings.command_timeout_seconds
        global_args = self._global_args(
            read_only=read_only, timeout=inner_timeout(limit) if pass_timeout else None, store=store
        )
        argv = [*self.command, *global_args, *args]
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
            raise WacliError(str(envelope.get("error") or f"wacli exited with code {returncode}"))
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
                async with await anyio.open_process(
                    argv,
                    # The MCP server speaks JSON-RPC on stdin; wacli must never read it.
                    stdin=subprocess.DEVNULL,
                    creationflags=_CREATION_FLAGS,
                ) as process:
                    assert process.stdout is not None and process.stderr is not None
                    async with anyio.create_task_group() as tg:
                        tg.start_soon(read_stdout, process, process.stdout)
                        tg.start_soon(read_stderr, process.stderr)
                    returncode = await process.wait()
        except TimeoutError as exc:
            raise WacliError(f"wacli timed out after {limit:g}s") from exc
        except OSError as exc:
            raise WacliError(f"could not start wacli ({self.command[0]!r}): {exc}") from exc
        if overflow:
            raise WacliError(
                f"wacli printed more than {self.max_stdout_bytes} bytes; narrow the query or lower `limit`"
            )
        return returncode, bytes(stdout), bytes(stderr_tail)

    async def _read(self, args: Sequence[str], *, store: str | None = None) -> Any:
        await self._refresh()
        return await self._run(args, store=store)

    async def _refresh(self) -> None:
        """Pull new messages with a short one-shot sync, at most once per `sync_max_age_seconds`.

        Failures are recorded in `sync_state`, not raised. When another wacli process owns the store
        (usually `wacli sync --follow`), the one-shot sync cannot run; that process keeps
        the store current instead.
        """
        settings = self.settings
        state = self.sync_state
        if settings.read_only or not settings.sync_before_read:
            return
        if state.attempted_at is not None and time.monotonic() - state.attempted_at < settings.sync_max_age_seconds:
            return
        async with self._write_lock:
            # Another caller may have synced while this one waited for the lock.
            if state.attempted_at is not None and time.monotonic() - state.attempted_at < settings.sync_max_age_seconds:
                return
            try:
                await self._run(
                    [
                        "sync",
                        "--once",
                        "--idle-exit",
                        f"{settings.sync_idle_exit_seconds:g}s",
                        "--presence-mode",
                        "quiet",
                    ],
                    read_only=False,
                    timeout=settings.sync_timeout_seconds,
                    # `--timeout` does not apply to sync; --idle-exit and our deadline bound it.
                    pass_timeout=False,
                )
            except WacliError as exc:
                message = str(exc)
                state.ok = False
                state.locked_by_other = any(marker in message.lower() for marker in _LOCKED_MARKERS)
                state.error = None if state.locked_by_other else message
            else:
                state.ok, state.locked_by_other, state.error = True, False, None
            state.attempted_at = time.monotonic()
