"""One WhatsApp message: what an agent sees of it, and how to read that from the JSON wacli prints."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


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
    # Only what this message's sender wrote, or a description such as "Sent image".
    text: str
    media_type: str = ""
    media_caption: str = ""
    filename: str = ""
    # The message this one replies to. Its text comes from the sender's app, which can make it up.
    reply_to_id: str = ""
    reply_to_sender_jid: str = ""
    reply_to_text: str = ""
    reaction_emoji: str = ""
    reaction_to_id: str = ""
    reaction_to_text: str = ""
    forwarded: bool = False
    edited: bool = False
    deleted: bool = False


def _own_line(raw: dict[str, Any]) -> str:
    """What wacli writes for this message itself, after the text of the message it replies to."""
    if media_type := (raw.get("MediaType") or "").strip():
        return f"Sent {media_type.lower().replace('_', ' ')}"
    return (raw.get("Text") or "").strip() or "(message)"


def _texts(raw: dict[str, Any]) -> tuple[str, str, str]:
    """The message's own text, the text it replies to, and the text it reacts to.

    wacli joins them in its display text: "> <quoted text>\\n<own text>" and "Reacted <emoji> to <text>". For a
    message it doesn't have, it writes "message" as the other text.
    """
    display, text = raw.get("DisplayText") or "", raw.get("Text") or ""
    if (raw.get("ReactionToID") or raw.get("ReactionEmoji")) and display.startswith("Reacted "):
        target = display.partition(" to ")[2]
        return "", "", "" if target == "message" else target
    # Messages that wacli stored before it kept `quoted_msg_id` have no sign of being a reply but these two texts.
    if display.startswith("> ") and display != text.strip():
        own = _own_line(raw)
        quoted = display[2:].removesuffix(f"\n{own}")
        # An unchanged text means that the two don't match, so where the quote ends is unknown.
        return own, "" if quoted in ("message", display[2:]) else quoted, ""
    return display or text, "", ""


def message_from(raw: dict[str, Any]) -> Message:
    """Read a message as wacli prints it. Storage internals such as media paths are dropped."""
    text, reply_to_text, reaction_to_text = _texts(raw)
    return Message(
        id=raw.get("MsgID", ""),
        chat_jid=raw.get("ChatJID", ""),
        chat_name=raw.get("ChatName", ""),
        sender_jid=raw.get("SenderJID", ""),
        sender_name=raw.get("SenderName", ""),
        timestamp=raw.get("Timestamp", ""),
        from_me=raw.get("FromMe", False),
        text=text,
        media_type=raw.get("MediaType", ""),
        media_caption=raw.get("MediaCaption", ""),
        filename=raw.get("Filename", ""),
        reply_to_id=raw.get("quoted_msg_id", ""),
        reply_to_sender_jid=raw.get("quoted_sender_jid", ""),
        reply_to_text=reply_to_text,
        reaction_emoji=raw.get("ReactionEmoji", ""),
        reaction_to_id=raw.get("ReactionToID", ""),
        reaction_to_text=reaction_to_text,
        forwarded=raw.get("IsForwarded", False),
        edited=raw.get("Edited", False),
        deleted=raw.get("Revoked", False) or raw.get("DeletedForMe", False),
    )
