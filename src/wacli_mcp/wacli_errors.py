"""What wacli's error texts mean to an agent.

wacli writes its errors for a person at a terminal: they name its flags and its database, or leave out
what to do next. `explain` is the one place that turns them into messages for an agent, which has only
this server's tools. To cover another error, add a line to `_MEANINGS`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


class WacliError(Exception):
    """wacli failed, timed out, or printed something unexpected. The message is meant for the agent."""

    def __init__(self, message: str, *, nothing_sent: bool = False, store_locked: bool = False) -> None:
        super().__init__(message)
        # wacli stopped before it could send. When false, a message it was sending may still have gone out.
        self.nothing_sent = nothing_sent
        # Another wacli process owns the store.
        self.store_locked = store_locked


@dataclass(frozen=True)
class _Meaning:
    # Matched only at the start of wacli's text, so a chat name quoted inside it can't select a meaning.
    text: str
    # `\1` is the first group in `text`.
    message: str
    # Empty for every command.
    commands: tuple[str, ...] = ()
    nothing_sent: bool = False
    store_locked: bool = False


# The texts are from wacli 0.26.1 and are the same in 0.30.2. The first match counts. Leave out an error that
# is already clear to an agent. Set `nothing_sent` only when wacli can't have sent anything before the error:
# the agent may send again.
_MEANINGS = (
    # The account and the store
    _Meaning(
        r"not authenticated|WhatsApp session was revoked",
        "wacli is not linked to a WhatsApp account. Ask the user to link it by running `wacli auth` in a terminal.",
        nothing_sent=True,
    ),
    _Meaning(
        r"store is locked",
        "Another wacli process is using the store and can't take this command. Try again in a moment, or ask the "
        "user to stop that process.",
        nothing_sent=True,
        store_locked=True,
    ),
    _Meaning(
        r"read-only mode: ",
        "wacli can't sync or send while the WACLI_READONLY environment variable is set. Ask the user to unset it.",
        nothing_sent=True,
    ),
    _Meaning(
        # The operating system's words, which end with a period on Windows only.
        r"(?:stat|CreateFile|GetFileAttributesEx) (.*)[\\/]wacli\.db: (.*?)\.?$",
        r"wacli can't open a message store in \1: \2. Ask the user to run `wacli auth` if the account is not linked "
        "yet, or to correct the store folder.",
    ),
    _Meaning(r"open read-only sqlite: database is locked", "wacli's message store is busy. Try again in a moment."),
    _Meaning(
        r"open read-only sqlite: (.*)",
        r"wacli can't read its message store: \1. Ask the user to check it with `wacli doctor`.",
    ),
    # The connection
    _Meaning(
        r'failed to dial whatsapp web websocket|Get "https://|could not reconnect after ',
        "wacli could not reach WhatsApp's servers. Check this computer's internet connection.",
        nothing_sent=True,
    ),
    _Meaning(
        r"context deadline exceeded",
        "wacli ran out of time. The user can allow more with WACLI_MCP_COMMAND_TIMEOUT_SECONDS.",
    ),
    # Chats, senders, times and message ids
    _Meaning(
        r"sql: no rows in result set",
        "No message with this id in this chat. Check the chat and id with list_messages.",
        commands=("messages context", "media download"),
    ),
    _Meaning(
        r"no local exact name match for (.*); supply a number or JID",
        r"No chat or contact is named exactly \1. Find its JID with list_chats or search_contacts.",
    ),
    _Meaning(
        r"recipient is required|invalid phone number|unexpected number of \w+ in JID|failed to parse device from JID",
        "The chat or sender is not one wacli can look up. Use a JID from list_chats or search_contacts, a phone "
        "number in international format, or the exact name.",
    ),
    _Meaning(
        r"unsupported time format (.*) \(use RFC3339 or YYYY-MM-DD\)",
        r"\1 is not a time wacli can read. Use a date like 2026-12-01, or a time with seconds and a time zone like "
        "2026-12-01T10:00:00-03:00.",
    ),
    # Downloads
    _Meaning(
        r"message has no downloadable media metadata",
        "This message has no attachment that wacli can download.",
    ),
    _Meaning(
        r"download failed with status code (?:403|404|410)",
        "WhatsApp's servers no longer have this file. The user's phone may upload it again: ask the user to run "
        "`wacli media download --chat <chat> --id <message id> --retry-on-phone`.",
    ),
    # Sends
    _Meaning(
        r"(?:request timed out in the send queue|request deadline passed|send spacing exceeded request timeout)"
        r" before dispatch",
        "wacli was still busy with earlier sends and did not get to this one.",
        nothing_sent=True,
    ),
    _Meaning(
        r"recipient is not on WhatsApp",
        "This phone number is not on WhatsApp.",
        nothing_sent=True,
    ),
    _Meaning(
        r"send text to the linked account itself is not supported",
        "wacli can't send to the user's own number.",
        nothing_sent=True,
    ),
    _Meaning(
        r"quoted message \S+ not found in local store",
        "This chat has no message with the id in `reply_to_message_id`. Check it with list_messages.",
        nothing_sent=True,
    ),
    _Meaning(
        r"cannot quote message|--reply-to-sender is required|stored quoted sender is invalid"
        r"|linked account \w+ is unavailable for quoted",
        "wacli can't quote this message. Send the text without `reply_to_message_id`.",
        nothing_sent=True,
    ),
)


def explain(command: str, text: str) -> WacliError:
    """The error to raise when `command`, such as "messages list", failed and wacli printed `text`.

    An error that `_MEANINGS` doesn't list keeps wacli's text.
    """
    for meaning in _MEANINGS:
        match = re.match(meaning.text, text)
        if match and (not meaning.commands or command in meaning.commands):
            return WacliError(
                match.expand(meaning.message), nothing_sent=meaning.nothing_sent, store_locked=meaning.store_locked
            )
    return WacliError(text)
