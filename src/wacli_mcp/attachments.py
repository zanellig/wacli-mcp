"""Turns messages, attachments and transcripts into tool results: one entry per message, inline photos, size limits.

`MediaLibrary` owns downloading and caching. This module decides what a result shows, so the tool
handlers in `server.py` only validate input and render.
"""

from __future__ import annotations

import base64
import json
from bisect import bisect_right
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from mcp.types import ImageContent, TextContent

from wacli_mcp.media import MediaError, MediaFile, MediaLibrary, Unavailable
from wacli_mcp.settings import Settings

MAX_PER_CALL = 20
# Inline only formats every client renders, and only files that start like one. A broken image in a
# tool result can make the model provider reject the whole request.
_IMAGE_SIGNATURES = {"image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n"}
# All inline photos in one result together may use this many times the per-photo limit.
_INLINE_TOTAL_FACTOR = 4
_TRUNCATED_MARK = " [...]"
# What shortening adds besides the kept text: the mark and the `"transcript_truncated": true` line.
# A transcript is shortened only when that saves characters, so the result grows with the cap.
_TRUNCATION_OVERHEAD = len(_TRUNCATED_MARK) + 64

Progress = Callable[[int, int, str], Awaitable[None]]


def to_json(payload: dict[str, Any]) -> str:
    """How every tool result is serialized. The `fit_` functions measure with it."""
    return json.dumps(payload, ensure_ascii=False, indent=1)


def _cap_transcripts(transcripts: list[tuple[dict[str, Any], str]], length: int) -> None:
    """Show at most `length` characters of each full text on its entry. Short texts stay whole."""
    for entry, text in transcripts:
        if len(text) > length + _TRUNCATION_OVERHEAD:
            entry["transcript"] = text[:length] + _TRUNCATED_MARK
            entry["transcript_truncated"] = True
        else:
            entry["transcript"] = text
            entry.pop("transcript_truncated", None)


def fit_transcripts(payload: dict[str, Any], entries: list[dict[str, Any]], limit: int) -> bool:
    """Shorten the longest transcripts in `entries` until `to_json(payload)` fits in `limit` characters.

    Cutting the rendered JSON instead would break it and drop every later item. All transcripts are
    capped at one length, the largest that fits, found by binary search over the whole serialized
    payload. Short transcripts stay whole. Shortened entries get `transcript_truncated`, and their
    `transcript_file`, when present, has the full text. If even empty transcripts don't fit, the text
    is left out (`transcript_omitted`). Returns whether the payload fits now.
    """
    full = [(entry, entry["transcript"]) for entry in entries if isinstance(entry.get("transcript"), str)]
    if len(to_json(payload)) <= limit:
        return True
    if not full:
        return False

    low, high, best = 0, max(len(text) for _, text in full), None
    while low <= high:
        middle = (low + high) // 2
        _cap_transcripts(full, middle)
        if len(to_json(payload)) <= limit:
            best, low = middle, middle + 1
        else:
            high = middle - 1
    if best is not None:
        _cap_transcripts(full, best)
        return True
    for entry, _ in full:
        entry.pop("transcript", None)
        entry.pop("transcript_truncated", None)
        entry["transcript_omitted"] = True
    return len(to_json(payload)) <= limit


def fit_messages(payload: dict[str, Any], limit: int) -> None:
    """Leave out the oldest messages of a `list_messages` result until `to_json(payload)` fits in `limit` characters.

    The agent continues with the last message's `timestamp` as `before`, which skips the rest of that second, so
    whole seconds are left out. If the newest second alone doesn't fit, a note says how to read the rest of it.
    The newest message always stays, even when it is too long by itself.
    """
    result = payload["result"]
    messages = result["messages"]
    times = [message["timestamp"] for message in messages]

    def size(count: int) -> int:
        return len(to_json({**payload, "result": {**result, "messages": messages[:count]}}))

    def most_that_fit() -> int:
        return bisect_right(range(len(messages)), limit, key=size) - 1

    if len(messages) < 2 or size(len(messages)) <= limit:
        return
    result["more_available"] = True
    end = most_that_fit()
    while end > 0 and times[end] == times[end - 1]:
        end -= 1
    if end < 1 and times[0] == times[1]:
        result["note"] = (
            "More messages of the last one's second didn't fit in this result, and `before` would skip them. "
            "To read them, call get_message_context with the last message's `id`, and `after` 0."
        )
        end = most_that_fit()
    del messages[max(end, 1) :]


@dataclass
class MediaResult:
    items: list[dict[str, Any]] = field(default_factory=list)
    images: list[TextContent | ImageContent] = field(default_factory=list)
    notes: dict[str, str] = field(default_factory=dict)


class Attachments:
    def __init__(self, library: MediaLibrary, settings: Settings) -> None:
        self.library = library
        self.settings = settings

    async def collect(
        self, store: str, chat_jid: str, message_ids: list[str], *, transcribe: bool, progress: Progress
    ) -> MediaResult:
        """Fetch each message's attachment. A failure is reported on its own item and doesn't stop the rest."""
        result = MediaResult()
        inline_left = self.settings.inline_image_max_bytes * _INLINE_TOTAL_FACTOR
        for done, message_id in enumerate(message_ids):
            await progress(done, len(message_ids), f"Fetching the attachment of message {message_id}")
            item: dict[str, Any] = {"id": message_id}
            result.items.append(item)
            try:
                media = await self.library.fetch(store, chat_jid, message_id)
            except MediaError as exc:
                item["error"] = str(exc)
                continue
            item.update(media_type=media.media_type, mime_type=media.mime_type, bytes=media.bytes, path=str(media.path))
            if self._inlinable(media):
                image = self._image(media) if media.bytes <= inline_left else None
                if image is not None:
                    inline_left -= media.bytes
                    item["shown_inline"] = True
                    result.images += [TextContent(type="text", text=f"Photo from message {message_id}:"), image]
                else:
                    result.notes["inline_note"] = (
                        "Some photos are not shown inline, to keep this result small. Open them from their `path`."
                    )
            if transcribe and media.is_audio_or_video:
                await self._add_transcript(item, media, result.notes)
        return result

    async def add_voice_transcripts(self, store: str, messages: list[dict[str, Any]]) -> dict[str, str]:
        """Add a `transcript` to the newest voice notes in a page of messages. Returns notes for the result."""
        notes: dict[str, str] = {}
        audio = [m for m in messages if m.get("media_type") == "audio"]
        unavailable = self.library.transcriber.unavailable_reason() if audio else None
        for message in audio[:MAX_PER_CALL]:
            chat_jid, message_id = message.get("chat_jid"), message.get("id")
            if not isinstance(chat_jid, str) or not isinstance(message_id, str):
                continue
            try:
                media = self.library.saved(store, chat_jid, message_id)
                if media is None:
                    if unavailable:
                        # Nothing saved and no way to transcribe: don't download a file that can't be used.
                        notes["transcription_unavailable"] = unavailable
                        continue
                    media = await self.library.fetch(store, chat_jid, message_id)
            except MediaError as exc:
                message["transcript_error"] = str(exc)
                continue
            await self._add_transcript(message, media, notes)
        if len(audio) > MAX_PER_CALL:
            notes["transcripts_note"] = (
                f"Only the newest {MAX_PER_CALL} voice notes were transcribed. "
                "Use `before` to page back, or get_media for specific messages."
            )
        return notes

    def _inlinable(self, media: MediaFile) -> bool:
        return (
            media.media_type == "image"
            and media.base_mime in _IMAGE_SIGNATURES
            and media.bytes <= self.settings.inline_image_max_bytes
        )

    def _image(self, media: MediaFile) -> ImageContent | None:
        try:
            data = media.path.read_bytes()
        except OSError:
            return None
        if not data.startswith(_IMAGE_SIGNATURES[media.base_mime]):
            return None
        return ImageContent(type="image", data=base64.b64encode(data).decode("ascii"), mime_type=media.base_mime)

    async def _add_transcript(self, entry: dict[str, Any], media: MediaFile, notes: dict[str, str]) -> None:
        try:
            transcript = await self.library.transcribe(media)
        except MediaError as exc:
            entry["transcript_error"] = str(exc)
            return
        if isinstance(transcript, Unavailable):
            notes["transcription_unavailable"] = transcript.reason
            return
        entry["transcript"] = transcript.text
        if transcript.language:
            entry["transcript_language"] = transcript.language
        entry["duration_seconds"] = transcript.duration_seconds
        saved = self.library.transcript_path(media)
        if saved.is_file():
            entry["transcript_file"] = str(saved)
