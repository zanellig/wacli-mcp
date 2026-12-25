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
    text: str
    media_type: str = ""
    media_caption: str = ""
    filename: str = ""
    reaction_emoji: str = ""
    reaction_to_id: str = ""
    forwarded: bool = False
    edited: bool = False
    deleted: bool = False


def message_from(raw: dict[str, Any]) -> Message:
    """Read a message as wacli prints it. Storage internals such as media paths are dropped."""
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
