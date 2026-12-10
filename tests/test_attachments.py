"""What a get_media or list_messages result holds: inline photos, transcripts and notes, within the size limit."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client
from mcp.types import ImageContent, TextContent

from wacli_mcp.attachments import fit_transcripts, to_json
from wacli_mcp.settings import Settings
from wacli_mcp.transcription import INSTALL_HINT

from fake_wacli import JPEG
from support import JID, Calls, FakeTranscriber, downloads, get_media, items_of, make_server, text_of

pytestmark = pytest.mark.anyio


# Inline photos


async def test_photos_are_shown_inline() -> None:
    result = await get_media(["PHOTO1", "STICKER1"])
    items = items_of(result)
    assert items["PHOTO1"]["shown_inline"] is True
    assert "shown_inline" not in items["STICKER1"], "stickers are WebP, which not every client renders"

    caption, image = result.content[1:]
    assert isinstance(caption, TextContent) and caption.text == "Photo from message PHOTO1:"
    assert isinstance(image, ImageContent) and image.mime_type == "image/jpeg"
    assert base64.b64decode(image.data) == Path(items["PHOTO1"]["path"]).read_bytes()


async def test_large_or_fake_photos_are_not_inlined(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WACLI_MCP_INLINE_IMAGE_MAX_BYTES", "500")
    result = await get_media(["PHOTO1", "BIGPHOTO1", "FAKEPHOTO1"])
    items = items_of(result)
    assert items["PHOTO1"].get("shown_inline") is True
    assert "shown_inline" not in items["BIGPHOTO1"]
    assert "shown_inline" not in items["FAKEPHOTO1"], "a file that is not really a JPEG must not be inlined"
    assert len(result.content) == 3


async def test_inline_photos_share_one_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WACLI_MCP_INLINE_IMAGE_MAX_BYTES", str(len(JPEG)))  # four photos fit in the total
    result = await get_media([f"PHOTO{n}" for n in range(1, 6)])
    payload = json.loads(text_of(result))
    shown = [item["id"] for item in payload["items"] if item.get("shown_inline")]
    assert shown == ["PHOTO1", "PHOTO2", "PHOTO3", "PHOTO4"]
    assert "not shown inline" in payload["inline_note"]
    assert sum(isinstance(block, ImageContent) for block in result.content) == 4


# Transcripts


async def test_transcribes_audio_and_video_once() -> None:
    transcriber = FakeTranscriber()
    first = items_of(await get_media(["VOICE1", "CLIP1", "PHOTO1"], transcriber=transcriber, transcribe=True))
    assert first["VOICE1"]["transcript"] == "words from VOICE1"
    assert first["VOICE1"]["transcript_language"] == "es"
    assert first["VOICE1"]["duration_seconds"] == 12.5
    assert first["CLIP1"]["transcript"] == "words from CLIP1"
    assert "transcript" not in first["PHOTO1"]

    second = items_of(await get_media(["VOICE1", "CLIP1"], transcriber=transcriber, transcribe=True))
    assert second["VOICE1"]["transcript"] == "words from VOICE1"
    assert len(transcriber.calls) == 2, "a second request must reuse the saved transcript"


async def test_no_transcription_unless_asked() -> None:
    transcriber = FakeTranscriber()
    items = items_of(await get_media(["VOICE1"], transcriber=transcriber))
    assert "transcript" not in items["VOICE1"]
    assert transcriber.calls == []


async def test_missing_transcription_extra_still_returns_files() -> None:
    transcriber = FakeTranscriber(reason=INSTALL_HINT)
    result = await get_media(["VOICE1"], transcriber=transcriber, transcribe=True)
    payload = json.loads(text_of(result))
    assert payload["transcription_unavailable"] == INSTALL_HINT
    assert Path(payload["items"][0]["path"]).is_file()
    assert transcriber.calls == []


async def test_transcription_failure_is_an_item_error() -> None:
    transcriber = FakeTranscriber(fail="CUDA out of memory")
    items = items_of(await get_media(["VOICE1", "PHOTO1"], transcriber=transcriber, transcribe=True))
    assert "CUDA out of memory" in items["VOICE1"]["transcript_error"]
    assert "path" in items["VOICE1"] and "path" in items["PHOTO1"]


async def test_list_messages_adds_voice_note_transcripts(monkeypatch: pytest.MonkeyPatch, calls: Calls) -> None:
    monkeypatch.setenv("FAKE_WACLI_VOICE_NOTES", "2")
    transcriber = FakeTranscriber()
    async with Client(make_server(sync_before_read=False, transcriber=transcriber)) as client:
        plain = json.loads(text_of(await client.call_tool("list_messages", {"chat": JID})))
        assert downloads(calls()) == [], "voice notes are only downloaded when asked"
        result = await client.call_tool("list_messages", {"chat": JID, "transcribe_audio": True})
    assert all("transcript" not in m for m in plain["result"]["messages"])
    messages = {m["id"]: m for m in json.loads(text_of(result))["result"]["messages"]}
    assert messages["VOICE0"]["transcript"] == "words from VOICE0"
    assert messages["VOICE1"]["transcript"] == "words from VOICE1"
    assert "transcript" not in messages["MSG1"]


async def test_list_messages_caps_transcripts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_WACLI_VOICE_NOTES", "21")
    transcriber = FakeTranscriber()
    async with Client(make_server(sync_before_read=False, transcriber=transcriber)) as client:
        result = await client.call_tool("list_messages", {"chat": JID, "limit": 50, "transcribe_audio": True})
    payload = json.loads(text_of(result))
    transcribed = [m for m in payload["result"]["messages"] if "transcript" in m]
    assert len(transcribed) == 20
    assert "newest 20" in payload["transcripts_note"]


async def test_list_messages_reports_missing_extra(monkeypatch: pytest.MonkeyPatch, calls: Calls) -> None:
    monkeypatch.setenv("FAKE_WACLI_VOICE_NOTES", "1")
    transcriber = FakeTranscriber(reason=INSTALL_HINT)
    async with Client(make_server(sync_before_read=False, transcriber=transcriber)) as client:
        result = await client.call_tool("list_messages", {"chat": JID, "transcribe_audio": True})
    assert json.loads(text_of(result))["transcription_unavailable"] == INSTALL_HINT
    assert downloads(calls()) == []


async def test_unsaved_transcript_has_no_file(monkeypatch: pytest.MonkeyPatch) -> None:
    from wacli_mcp import media

    real_write = media._write_json  # pyright: ignore[reportPrivateUsage]

    def failing_write(path: Path, data: dict[str, Any]) -> None:
        if path.name.startswith(".transcript-"):
            raise OSError("disk full")
        real_write(path, data)

    monkeypatch.setattr(media, "_write_json", failing_write)
    items = items_of(await get_media(["VOICE1"], transcriber=FakeTranscriber(), transcribe=True))
    assert items["VOICE1"]["transcript"] == "words from VOICE1"
    assert "transcript_file" not in items["VOICE1"]


async def test_saved_transcripts_work_without_the_extra(monkeypatch: pytest.MonkeyPatch, calls: Calls) -> None:
    await get_media(["VOICE0"], transcriber=FakeTranscriber(), transcribe=True)
    missing = FakeTranscriber(reason=INSTALL_HINT)

    items = items_of(await get_media(["VOICE0"], transcriber=missing, transcribe=True))
    assert items["VOICE0"]["transcript"] == "words from VOICE0"

    monkeypatch.setenv("FAKE_WACLI_VOICE_NOTES", "2")
    async with Client(make_server(sync_before_read=False, transcriber=missing)) as client:
        payload = json.loads(text_of(await client.call_tool("list_messages", {"chat": JID, "transcribe_audio": True})))
    messages = {m["id"]: m for m in payload["result"]["messages"]}
    assert messages["VOICE0"]["transcript"] == "words from VOICE0"
    assert "transcript" not in messages["VOICE1"]
    assert payload["transcription_unavailable"] == INSTALL_HINT
    assert len(downloads(calls())) == 1, "VOICE1 has no saved transcript and can't be transcribed: no download"
    assert missing.calls == []


# Fitting the result into the output limit


async def test_full_batch_of_transcripts_stays_valid_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Twenty long transcripts under a long media folder, at the default output limit."""
    monkeypatch.setenv("WACLI_MCP_MEDIA_DIR", str(tmp_path / ("long-folder-name-" * 8) / "media"))
    transcriber = FakeTranscriber(text="una palabra bastante larga " * 400)
    result = await get_media([f"VOICE{n}" for n in range(20)], transcriber=transcriber, transcribe=True)
    text = text_of(result)
    assert len(text) <= Settings().max_output_chars
    items = items_of(result)
    assert len(items) == 20
    assert all(item["transcript_truncated"] and Path(item["transcript_file"]).is_file() for item in items.values())


async def test_long_transcripts_are_shortened_not_the_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WACLI_MCP_MAX_OUTPUT_CHARS", "20000")
    transcriber = FakeTranscriber(text="palabra " * 4000)
    result = await get_media(["VOICE1", "VOICE2", "VOICE3"], transcriber=transcriber, transcribe=True)
    assert len(text_of(result)) <= 20_000
    items = items_of(result)  # still valid JSON, with every item present
    assert set(items) == {"VOICE1", "VOICE2", "VOICE3"}
    for item in items.values():
        assert item["transcript_truncated"] is True and item["transcript"].endswith("[...]")
        saved = json.loads(Path(item["transcript_file"]).read_text(encoding="utf-8"))
        assert saved["text"] == transcriber.text


async def test_result_too_large_without_transcripts_is_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WACLI_MCP_MAX_OUTPUT_CHARS", "1500")
    result = await get_media([f"VOICE{n}" for n in range(20)], transcriber=FakeTranscriber(), transcribe=True)
    assert result.is_error
    assert "fewer message_ids" in text_of(result)


def test_fitting_never_fails_where_a_smaller_limit_fit() -> None:
    """A transcript made whole loses its mark and flag, so a result can shrink as the cap grows.

    Fitting must still be monotonic: if a result fits under one limit, it fits under every larger one.
    """
    lengths = [8, 30, 31, 70, 75, 140, 400, 1200]

    def fitted(limit: int) -> bool:
        entries = [{"id": f"M{n}", "transcript": "ab cd " * (length // 6 + 1)} for n, length in enumerate(lengths)]
        payload = {"notice": "untrusted", "items": entries}
        fits = fit_transcripts(payload, entries, limit)
        assert fits == (len(to_json(payload)) <= limit)
        return fits

    outcomes = [fitted(limit) for limit in range(200, 2_400, 3)]
    first = outcomes.index(True)
    assert all(outcomes[first:]), [200 + 3 * n for n, fits in enumerate(outcomes) if n > first and not fits][:5]


def test_fitting_keeps_short_transcripts_whole_when_that_fits() -> None:
    """Shortening a short transcript makes it longer (mark plus flag), so the search must not get stuck there.

    Nineteen 25-character transcripts and one long one: only caps that keep the short ones whole fit.
    """

    def entries() -> list[dict[str, Any]]:
        return [{"id": f"S{n}", "transcript": "x" * 25} for n in range(19)] + [{"id": "LONG", "transcript": "y" * 5000}]

    expected = entries()
    expected[-1].update(transcript="y" * 30 + " [...]", transcript_truncated=True)
    limit = len(to_json({"items": expected}))

    items = entries()
    payload = {"items": items}
    assert fit_transcripts(payload, items, limit)
    assert len(to_json(payload)) <= limit
    assert all(item["transcript"] == "x" * 25 for item in items[:19])
