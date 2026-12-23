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
from dataclasses import dataclass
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


def emit(event: str, **data: object) -> None:
    print(json.dumps({"event": event, "data": data, "ts": 0}), file=sys.stderr, flush=True)


def follow(events: tuple[str, ...]) -> NoReturn:
    for event in events:
        emit(event)
    if "logged_out" in events:
        sys.exit(0)
    time.sleep(600)
    sys.exit(0)


def main() -> None:
    argv = sys.argv[1:]
    config = FakeWacliConfig.from_environment()
    if config.log:
        with open(config.log, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(argv) + "\n")

    read_only = "--read-only" in argv
    rest: list[str] = []
    skip = False
    for index, arg in enumerate(argv):
        if skip:
            skip = False
            continue
        if arg in GLOBAL_FLAGS_WITH_VALUE and index + 1 < len(argv):
            skip = True
            continue
        if arg in GLOBAL_SWITCHES:
            continue
        rest.append(arg)
    command = " ".join(rest[:2])
    matches = NO_MATCH not in rest

    failing, _, error = config.fail.partition(": ")
    if error and " ".join(rest).startswith(failing):
        if "--events" in rest:
            emit("error", message=error)
            sys.exit(1)
        print("warning: 5 sends in the last minute", file=sys.stderr)
        reply(error=error)
    if rest[:1] == ["doctor"]:
        # Each named account gets its own store, as in wacli.
        account = argv[argv.index("--account") + 1] if "--account" in argv else config.default_account
        store = argv[argv.index("--store") + 1] if "--store" in argv else f"/fake/stores/{account}"
        report = {
            "authenticated": True,
            "connected": False,
            "store_dir": str(config.locked_store or store),
            "lock_held": config.locked_store is not None,
            "store": {"messages": 1, "last_sync_at": config.last_sync_at},
        }
        reply({**report, "store_error": config.store_error} if config.store_error else report)
    if rest[:1] == ["sync"]:
        follow(config.sync_events)
    if command == "chats list":
        name = "x" * config.huge if config.huge else "Ada"
        chat = {"jid": MESSAGE["ChatJID"], "kind": "dm", "name": name, "unread": True, "unread_count": 1}
        reply([chat] if matches else None)
    if command == "chats show":
        jid = rest[rest.index("--jid") + 1]
        if jid.startswith("999"):
            reply(error=NO_ROWS)
        reply({"jid": jid, "name": CHAT_NAMES.get(jid, "Ada")})
    if command in {"messages list", "messages search"}:
        voice_notes = [
            {**MESSAGE, "MsgID": f"VOICE{n}", "Text": "[Audio]", "DisplayText": "Sent audio", "MediaType": "audio"}
            for n in range(config.voice_notes)
        ]
        reply(
            {
                "fts": True,
                "messages": [MESSAGE, *voice_notes] if matches else None,
                "page": {"has_more": matches, "next_cursor": "c1" if matches else None},
                "source": {"last_sync_at": "2026-11-24T10:01:00Z", "scope": "local_archive"},
            }
        )
    if command == "messages context":
        if rest[rest.index("--id") + 1] not in {"MSG1", "MSG2"}:
            reply(error=NO_ROWS)
        reply([MESSAGE, {**MESSAGE, "MsgID": "MSG2", "Text": "Sure", "DisplayText": "Sure", "FromMe": True}])
    if command == "contacts search":
        reply([{"jid": MESSAGE["ChatJID"], "phone": "15551234567", "name": "Ada"}] if matches else None)
    if command == "send text":
        if read_only:
            reply(error="read-only mode: command would intentionally modify WhatsApp or the local store")
        to = config.send_to or rest[rest.index("--to") + 1]
        reply({"sent": True, "to": to, "id": "SENT1"})
    if command == "media download":
        message_id = rest[rest.index("--id") + 1]
        output = Path(rest[rest.index("--output") + 1])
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
                "chat": rest[rest.index("--chat") + 1],
                "id": message_id,
                "path": str(path),
                "bytes": len(content),
                "media_type": media_type,
                "mime_type": mime_type,
                "downloaded": True,
                "read_only": read_only,
                "recorded": False,
            }
        )
    reply(error=f"fake wacli: unsupported command {rest!r}")


if __name__ == "__main__":
    main()
