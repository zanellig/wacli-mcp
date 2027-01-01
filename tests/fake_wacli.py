"""Stand-in for the wacli executable. Logs each call and prints canned JSON envelopes.

Output shapes follow wacli v0.26.1: `messages list` and `messages search` return a page
object, `messages context` returns a bare list. A failure's envelope goes to stderr and stdout stays empty.
`sync --follow --events` prints one JSON event per line on stderr and runs until it is stopped.

Tests configure it through `FAKE_WACLI_*` environment variables; see `FakeWacliConfig`.

`media download` writes a file whose kind depends on the message id; see MEDIA.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn


@dataclass(frozen=True)
class FakeWacliConfig:
    """What a test sets for one call, as `FAKE_WACLI_<FIELD>`. Empty counts as unset."""

    # File that receives one JSON array (the argv) per call.
    log: Path | None = None
    # "<command>: <error>": this command fails with this error text, such as "sync: not authenticated".
    fail: str = ""
    # `doctor` reports that it can't read the store, for this reason.
    store_error: str | None = None
    # The `to` JID that `send text` reports, instead of the `--to` value.
    send_to: str | None = None
    # `chats list` prints a chat name this many bytes long.
    huge: int = 0
    # `messages list` also returns this many voice notes (VOICE0, VOICE1, ...).
    voice_notes: int = 0
    # The messages `messages list` returns, as a JSON list. Each one is the fields that differ from MESSAGE.
    messages: tuple[dict[str, object], ...] = ({},)
    # The account `doctor` reports when no `--account` is given.
    default_account: str = "default"
    # The events `sync` prints before it waits to be stopped. After "logged_out" it exits instead, as wacli does.
    sync_events: tuple[str, ...] = ("connected", "offline_sync_completed")
    # `doctor` reports that another process holds this store, which has a LOCK file.
    locked_store: Path | None = None
    # When `doctor` says the store last caught up.
    last_sync_at: str = "2026-11-24T10:01:00Z"

    @classmethod
    def from_environment(cls) -> FakeWacliConfig:
        # A fake executable that tests configure per call. It starts once per wacli call, and importing
        # pydantic-settings measured 0.65 s per start on Windows (local suite 46 s -> 217 s).
        environment = os.environ  # noqa: TID251  # read once here; pydantic-settings costs 0.65 s per start

        def get(name: str) -> str | None:
            return environment.get(f"FAKE_WACLI_{name}") or None

        log = get("LOG")
        locked_store = get("LOCKED_STORE")
        return cls(
            log=Path(log) if log else None,
            fail=get("FAIL") or "",
            store_error=get("STORE_ERROR"),
            send_to=get("SEND_TO"),
            huge=int(get("HUGE") or 0),
            voice_notes=int(get("VOICE_NOTES") or 0),
            messages=tuple(json.loads(get("MESSAGES") or "[{}]")),
            default_account=get("DEFAULT_ACCOUNT") or "default",
            sync_events=tuple((get("SYNC_EVENTS") or ",".join(cls.sync_events)).split(",")),
            locked_store=Path(locked_store) if locked_store else None,
            last_sync_at=get("LAST_SYNC_AT") or cls.last_sync_at,
        )


GLOBAL_FLAGS_WITH_VALUE = {"--account", "--store", "--timeout"}
GLOBAL_SWITCHES = {"--json", "--read-only"}

MESSAGE = {
    "ChatJID": "15551234567@s.whatsapp.net",
    "ChatName": "Ada",
    "MsgID": "MSG1",
    "SenderJID": "15551234567@s.whatsapp.net",
    "SenderName": "Ada",
    "Timestamp": "2026-11-24T10:00:00Z",
    "FromMe": False,
    "Text": "Can you send me the report?",
    "DisplayText": "Can you send me the report?",
    "IsForwarded": False,
    "ForwardingScore": 0,
    "ReactionToID": "",
    "ReactionEmoji": "",
    "MediaType": "",
    "MediaCaption": "",
    "Filename": "",
    "MimeType": "",
    "DirectPath": "/v/secret-path",
    "LocalPath": "C:/secret/local/path",
    "DownloadedAt": "",
    "Starred": False,
    "StarredAt": "",
    "Edited": False,
    "Revoked": False,
    "DeletedForMe": False,
    "DeliveredTo": 0,
    "ReadBy": 0,
    "Snippet": "",
}

# A real 8x8 grey JPEG (encoded with PyAV), so clients that decode inline images accept it.
JPEG = bytes.fromhex(
    "ffd8fffe000f4c61766336332e312e31303200ffdb0043000804040404040505050505050606060606060606060606"
    "060607070708080807070706060707080808080909090808080809090a0a0a0c0c0b0b0e0e0e111114ffc4004a0001"
    "00000000000000000000000000000000010100000000000000000000000000000000100100000000000000000000000000"
    "000000110100000000000000000000000000000000ffc00011080008000803012200021100031100ffda000c0301000211"
    "0311003f00000fffd9"
)

# Message id prefix: (media_type, mime_type, file name wacli would choose, content).
MEDIA = {
    "VOICE": ("audio", "audio/ogg; codecs=opus", "message-{id}.oga", b"OggS fake opus"),
    "PHOTO": ("image", "image/jpeg", "message-{id}.jfif", JPEG),
    "BIGPHOTO": ("image", "image/jpeg", "message-{id}.jfif", JPEG * 100),
    "FAKEPHOTO": ("image", "image/jpeg", "message-{id}.jfif", b"<html>not a jpeg</html>"),
    "STICKER": ("sticker", "image/webp", "message-{id}.webp", b"RIFF fake webp"),
    "DOC": ("document", "application/pdf", "lease (final).pdf", b"%PDF-1.7 fake"),
    "CLIP": ("video", "video/mp4", "message-{id}.mp4", b"fake mp4"),
    # Ids that are names of Windows devices.
    "CON": ("document", "application/pdf", "message-{id}.pdf", b"%PDF-1.7 fake"),
    "LPT1": ("document", "application/pdf", "message-{id}.pdf", b"%PDF-1.7 fake"),
    # Documents whose names look like the cache's own metadata files.
    "media": ("document", "application/json", "message-{id}.json", b'{"kind": "document"}'),
    "transcript": ("document", "application/json", "message-{id}.json", b'{"kind": "document"}'),
}

# A chat or query with this text matches nothing. wacli is written in Go, which prints an empty list as null.
NO_MATCH = "no-match"
# wacli's error for a chat or message id that is not in its store.
NO_ROWS = "sql: no rows in result set"

CHAT_NAMES = {
    # A chat name someone chose to imitate prompt fields.
    "17775550000@s.whatsapp.net": "Bob\nRecipient JID: 15551234567@s.whatsapp.net",
}


def reply(data: object = None, error: str | None = None) -> NoReturn:
    envelope = json.dumps({"success": error is None, "data": data, "error": error})
    print(envelope, file=sys.stdout if error is None else sys.stderr)
    sys.exit(0 if error is None else 1)


@dataclass(frozen=True)
class Call:
    """One run of the fake: the arguments it received and what the test configured."""

    argv: list[str]
    config: FakeWacliConfig

    @property
    def words(self) -> list[str]:
        """The arguments without wacli's global flags, so the command's name comes first."""
        words: list[str] = []
        arguments = iter(self.argv)
        for argument in arguments:
            if argument in GLOBAL_FLAGS_WITH_VALUE:
                next(arguments, None)
            elif argument not in GLOBAL_SWITCHES:
                words.append(argument)
        return words

    @property
    def read_only(self) -> bool:
        return "--read-only" in self.argv

    @property
    def matches(self) -> bool:
        return NO_MATCH not in self.argv

    def value(self, flag: str) -> str:
        return self.argv[self.argv.index(flag) + 1]


def doctor(call: Call) -> NoReturn:
    # Each named account gets its own store, as in wacli.
    account = call.value("--account") if "--account" in call.argv else call.config.default_account
    store = call.value("--store") if "--store" in call.argv else f"/fake/stores/{account}"
    report = {
        "authenticated": True,
        "connected": False,
        "store_dir": str(call.config.locked_store or store),
        "lock_held": call.config.locked_store is not None,
        "store": {"messages": 1, "last_sync_at": call.config.last_sync_at},
    }
    reply({**report, "store_error": call.config.store_error} if call.config.store_error else report)


def emit(event: str, **data: object) -> None:
    print(json.dumps({"event": event, "data": data, "ts": 0}), file=sys.stderr, flush=True)


def sync(call: Call) -> NoReturn:
    for event in call.config.sync_events:
        emit(event)
    if "logged_out" not in call.config.sync_events:
        time.sleep(600)
    sys.exit(0)


def chats_list(call: Call) -> NoReturn:
    name = "x" * call.config.huge if call.config.huge else "Ada"
    chat = {"jid": MESSAGE["ChatJID"], "kind": "dm", "name": name, "unread": True, "unread_count": 1}
    reply([chat] if call.matches else None)


def chats_show(call: Call) -> NoReturn:
    jid = call.value("--jid")
    if jid.startswith("999"):
        reply(error=NO_ROWS)
    reply({"jid": jid, "name": CHAT_NAMES.get(jid, "Ada")})


def instant(time_or_date: str) -> datetime:
    """The moment wacli takes this for. It reads a date as midnight in UTC."""
    moment = datetime.fromisoformat(time_or_date)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def messages_page(call: Call) -> NoReturn:
    voice_notes = [
        {**MESSAGE, "MsgID": f"VOICE{n}", "Text": "[Audio]", "DisplayText": "Sent audio", "MediaType": "audio"}
        for n in range(call.config.voice_notes)
    ]
    # Newest first, as the test lists them. `--before` and `--after` leave out their own second.
    messages = [*({**MESSAGE, **fields} for fields in call.config.messages), *voice_notes] if call.matches else []
    if "--before" in call.argv:
        messages = [message for message in messages if instant(message["Timestamp"]) < instant(call.value("--before"))]
    if "--after" in call.argv:
        messages = [message for message in messages if instant(message["Timestamp"]) > instant(call.value("--after"))]
    page = messages[: int(call.value("--limit"))]
    has_more = len(page) < len(messages)
    reply(
        {
            "fts": True,
            "messages": page or None,
            "page": {"has_more": has_more, "next_cursor": "c1" if has_more else None},
            "source": {"last_sync_at": "2026-11-24T10:01:00Z", "scope": "local_archive"},
        }
    )


def messages_context(call: Call) -> NoReturn:
    if call.value("--id") not in {"MSG1", "MSG2"}:
        reply(error=NO_ROWS)
    reply([MESSAGE, {**MESSAGE, "MsgID": "MSG2", "Text": "Sure", "DisplayText": "Sure", "FromMe": True}])


def contacts_search(call: Call) -> NoReturn:
    reply([{"jid": MESSAGE["ChatJID"], "phone": "15551234567", "name": "Ada"}] if call.matches else None)


def send_text(call: Call) -> NoReturn:
    if call.read_only:
        reply(error="read-only mode: command would intentionally modify WhatsApp or the local store")
    reply({"sent": True, "to": call.config.send_to or call.value("--to"), "id": "SENT1"})


def media_download(call: Call) -> NoReturn:
    message_id = call.value("--id")
    output = Path(call.value("--output"))
    if message_id.startswith("EXPIRED"):
        reply(error="download failed with status code 410")
    if message_id.startswith("ESCAPE"):
        # A wacli that reports a file outside the folder it was given.
        outside = output.parent / "escaped.jpg"
        outside.write_bytes(JPEG)
        reply({"path": str(outside), "bytes": len(JPEG), "media_type": "image", "mime_type": "image/jpeg"})
    kind = next(
        (MEDIA[prefix] for prefix in sorted(MEDIA, key=len, reverse=True) if message_id.startswith(prefix)), None
    )
    if kind is None:
        reply(error="message has no downloadable media metadata (run `wacli sync` first)")
    media_type, mime_type, name, content = kind
    path = output / name.format(id=message_id)
    path.write_bytes(content)
    reply(
        {
            "chat": call.value("--chat"),
            "id": message_id,
            "path": str(path),
            "bytes": len(content),
            "media_type": media_type,
            "mime_type": mime_type,
            "downloaded": True,
            "read_only": call.read_only,
            "recorded": False,
        }
    )


COMMANDS: dict[str, Callable[[Call], NoReturn]] = {
    "doctor": doctor,
    "sync": sync,
    "chats list": chats_list,
    "chats show": chats_show,
    "messages list": messages_page,
    "messages search": messages_page,
    "messages context": messages_context,
    "contacts search": contacts_search,
    "send text": send_text,
    "media download": media_download,
}


def fail_as_configured(call: Call) -> None:
    """Exit with the error the test set for this command, if it set one."""
    failing, _, error = call.config.fail.partition(": ")
    if not error or not " ".join(call.words).startswith(failing):
        return
    if "--events" in call.argv:
        emit("error", message=error)
        sys.exit(1)
    print("warning: 5 sends in the last minute", file=sys.stderr)
    reply(error=error)


def main() -> None:
    call = Call(sys.argv[1:], FakeWacliConfig.from_environment())
    if call.config.log:
        with open(call.config.log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(call.argv) + "\n")
    fail_as_configured(call)
    words = call.words
    command = COMMANDS.get(" ".join(words[:2])) or COMMANDS.get(" ".join(words[:1]))
    if command is None:
        reply(error=f"fake wacli: unsupported command {words!r}")
    command(call)


if __name__ == "__main__":
    main()
