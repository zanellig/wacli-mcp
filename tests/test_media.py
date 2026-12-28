"""MediaLibrary: downloads, the cache folder layout, store resolution and transcription jobs."""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

import anyio
import anyio.to_thread
import pytest
from mcp.client import Client

from wacli_mcp.media import MediaError, MediaFile, MediaLibrary, extension_for
from wacli_mcp.settings import Settings
from wacli_mcp.transcription import INSTALL_HINT, Transcript
from wacli_mcp.wacli import Wacli

from support import FAKE_WACLI, JID, Calls, FakeTranscriber, downloads, get_media, items_of, make_server, text_of

pytestmark = pytest.mark.anyio


# Downloads


async def test_downloads_read_only_with_readable_names(calls: Calls, media_dir: Path) -> None:
    result = await get_media(["PHOTO1", "DOC1", "STICKER1", "VOICE1"])
    items = items_of(result)

    paths = {message_id: Path(item["path"]) for message_id, item in items.items()}
    assert paths["PHOTO1"].name == "PHOTO1.jpg", "image/jpeg must not keep wacli's .jfif name"
    assert paths["DOC1"].name == "DOC1.pdf"
    assert paths["STICKER1"].name == "STICKER1.webp"
    assert paths["VOICE1"].name == "VOICE1.ogg"
    for path in paths.values():
        assert path.is_file() and media_dir.resolve() in path.parents
    assert items["DOC1"]["mime_type"] == "application/pdf"
    assert items["VOICE1"]["media_type"] == "audio"
    assert not list(media_dir.rglob(".download-*")), "staging folders must be removed"

    for argv in downloads(calls()):
        assert "--read-only" in argv
        assert argv[argv.index("--chat") + 1] == JID


async def test_downloads_are_reused(calls: Calls) -> None:
    first = items_of(await get_media(["PHOTO1", "VOICE1"]))
    second = items_of(await get_media(["VOICE1", "PHOTO1", "PHOTO1"]))
    assert first == second
    assert len(downloads(calls())) == 2


async def test_one_bad_item_does_not_fail_the_batch() -> None:
    items = items_of(await get_media(["EXPIRED1", "TEXTONLY1", "PHOTO1"]))
    assert items["EXPIRED1"]["error"].startswith("WhatsApp's servers no longer have this file.")
    assert "--retry-on-phone" in items["EXPIRED1"]["error"]
    assert "no attachment" in items["TEXTONLY1"]["error"]
    assert "path" in items["PHOTO1"]


async def test_file_outside_the_download_folder_is_refused() -> None:
    for _ in range(2):
        items = items_of(await get_media(["ESCAPE1"]))
        assert "somewhere other than" in items["ESCAPE1"]["error"]
        assert "path" not in items["ESCAPE1"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"chat": "Ada", "message_ids": ["PHOTO1"]},
        {"chat": "--help", "message_ids": ["PHOTO1"]},
        {"chat": JID, "message_ids": ["../../etc"]},
        {"chat": JID, "message_ids": ["PHOTO1\n--output"]},
        {"chat": JID, "message_ids": []},
        {"chat": JID, "message_ids": [f"PHOTO{n}" for n in range(21)]},
    ],
)
async def test_invalid_input_is_refused(calls: Calls, arguments: dict[str, Any]) -> None:
    async with Client(make_server()) as client:
        result = await client.call_tool("get_media", arguments)
    assert result.is_error
    assert downloads(calls()) == []


async def test_phone_number_chat_becomes_a_jid(calls: Calls) -> None:
    async with Client(make_server()) as client:
        await client.call_tool("get_media", {"chat": "+1 555 123 4567", "message_ids": ["PHOTO1"]})
    (argv,) = downloads(calls())
    assert argv[argv.index("--chat") + 1] == JID


@pytest.mark.parametrize(
    ("mime_type", "suffix", "expected"),
    [
        ("image/jpeg", ".jfif", ".jpg"),
        ("audio/ogg; codecs=opus", ".oga", ".ogg"),
        ("application/pdf", ".pdf", ".pdf"),
        ("application/x-unknown-kind", ".BLOB", ".blob"),
        ("application/x-unknown-kind", ".a b", ""),
        ("", "", ""),
    ],
)
def test_extension_for(mime_type: str, suffix: str, expected: str) -> None:
    assert extension_for(mime_type, suffix) == expected


async def test_disk_errors_become_item_errors(media_dir: Path) -> None:
    media_dir.parent.mkdir(parents=True, exist_ok=True)
    media_dir.write_text("not a folder", encoding="utf-8")
    items = items_of(await get_media(["PHOTO1", "VOICE1"]))
    assert all("could not create the media folder" in item["error"] for item in items.values())


# Cache identity


async def test_ids_that_look_alike_on_disk_stay_separate(calls: Calls) -> None:
    items = items_of(await get_media(["PHOTO.1", "PHOTO_1"]))
    assert items["PHOTO.1"]["path"] != items["PHOTO_1"]["path"]
    assert Path(items["PHOTO.1"]["path"]).name.startswith("PHOTO_1.")
    assert len(downloads(calls())) == 2


async def test_cache_is_scoped_to_the_wacli_account(calls: Calls) -> None:
    async def fetch(account: str, transcriber: FakeTranscriber) -> dict[str, Any]:
        server = make_server(account=account, transcriber=transcriber)
        async with Client(server) as client:
            result = await client.call_tool("get_media", {"chat": JID, "message_ids": ["VOICE1"], "transcribe": True})
        return items_of(result)["VOICE1"]

    first, second = FakeTranscriber(text="from account a"), FakeTranscriber(text="from account b")
    assert (await fetch("a", first))["transcript"] == "from account a"
    assert (await fetch("b", second))["transcript"] == "from account b", "account b must not see a's transcript"
    assert len(downloads(calls())) == 2
    assert (await fetch("b", second))["transcript"] == "from account b"
    assert len(downloads(calls())) == 2 and len(second.calls) == 1


async def test_attachment_names_never_clash_with_metadata(calls: Calls) -> None:
    """A document named like the manifest or a transcript must not overwrite it or be deleted."""
    first = items_of(await get_media(["media", "transcript-x"]))
    assert Path(first["media"]["path"]).read_bytes() == b'{"kind": "document"}'
    assert Path(first["transcript-x"]["path"]).is_file()
    assert items_of(await get_media(["media", "transcript-x"])) == first
    assert len(downloads(calls())) == 2


async def test_accounts_never_share_a_path() -> None:
    async def path_for(account: str) -> str:
        async with Client(make_server(account=account)) as client:
            result = await client.call_tool("get_media", {"chat": JID, "message_ids": ["PHOTO1"]})
        return items_of(result)["PHOTO1"]["path"]

    assert await path_for("a") != await path_for("b")


async def test_ids_that_differ_only_in_case_stay_separate(calls: Calls) -> None:
    """On Windows and macOS disks, `PHOTOab` and `PHOTOAB` would be one folder."""
    items = items_of(await get_media(["PHOTOAB", "PHOTOab"]))
    plain, generated = (Path(items[message_id]["path"]).parent for message_id in ("PHOTOAB", "PHOTOab"))
    assert plain.name == "PHOTOAB"
    # An id that spells the other one's folder, as far as an id can, gets a folder of its own.
    lookalike = generated.name.lstrip("~").upper()
    spelled = Path(items_of(await get_media([lookalike]))[lookalike]["path"]).parent
    assert len({str(folder).lower() for folder in (plain, generated, spelled)}) == 3
    assert len(downloads(calls())) == 3


async def test_no_path_uses_a_name_windows_reserves(media_dir: Path) -> None:
    """Windows opens a device, not a file, for a path with a part such as `CON` or `LPT1.pdf`."""
    items = items_of(await get_media(["CON", "LPT1"]))
    for item in items.values():
        parts = Path(item["path"]).relative_to(media_dir.resolve()).parts
        assert not {part.split(".")[0].upper() for part in parts} & {"CON", "LPT1"}


async def test_store_paths_that_differ_only_in_case_stay_separate(tmp_path: Path) -> None:
    """Windows folders can be case-sensitive, so `Team` and `team` may be two different stores."""

    async def path_in(store: str) -> Path:
        async with Client(make_server(store=str(tmp_path / store))) as client:
            result = await client.call_tool("get_media", {"chat": JID, "message_ids": ["PHOTO1"]})
        return Path(items_of(result)["PHOTO1"]["path"])

    upper, lower = await path_in("Team"), await path_in("team")
    assert str(upper).lower() != str(lower).lower()
    # The manifest is what tells whether a saved file belongs to this store.
    owners = [json.loads((path.parent / ".media.json").read_bytes())["identity"] for path in (upper, lower)]
    assert [Path(owner["store_dir"]).name for owner in owners] == ["Team", "team"]


# Store resolution


async def test_one_server_follows_a_change_of_default_account(monkeypatch: pytest.MonkeyPatch, calls: Calls) -> None:
    """wacli resolves its default account on every run; the cache must follow it, not the first answer."""
    async with Client(make_server()) as client:

        async def path_as(account: str) -> str:
            monkeypatch.setenv("FAKE_WACLI_DEFAULT_ACCOUNT", account)
            result = await client.call_tool("get_media", {"chat": JID, "message_ids": ["PHOTO1"]})
            return items_of(result)["PHOTO1"]["path"]

        path_a, path_b = await path_as("a"), await path_as("b")
        assert path_a != path_b
        assert await path_as("a") == path_a

    pinned = downloads(calls())
    stores = [os.path.realpath(f"/fake/stores/{account}") for account in ("a", "b")]
    assert [argv[argv.index("--store") + 1] for argv in pinned] == stores
    assert all("--account" not in argv for argv in pinned)


async def test_transcribed_listing_reads_one_store(monkeypatch: pytest.MonkeyPatch, calls: Calls) -> None:
    monkeypatch.setenv("FAKE_WACLI_VOICE_NOTES", "1")
    async with Client(make_server(transcriber=FakeTranscriber())) as client:
        await client.call_tool("list_messages", {"chat": JID, "transcribe_audio": True})
    reads = [argv for argv in calls() if "messages" in argv or "download" in argv]
    assert [argv[argv.index("--store") + 1] for argv in reads] == [os.path.realpath("/fake/stores/default")] * 2


@pytest.mark.skipif(sys.platform == "win32", reason="creating symlinks needs extra privileges on Windows")
async def test_store_with_a_link_then_dotdot_matches_wacli(tmp_path: Path) -> None:
    """wacli drops `current/..` as text before following links, so `current/../store` is accounts/store."""
    (tmp_path / "archive" / "team").mkdir(parents=True)
    (tmp_path / "archive" / "store").mkdir()
    (tmp_path / "accounts" / "store").mkdir(parents=True)
    (tmp_path / "accounts" / "current").symlink_to(tmp_path / "archive" / "team", target_is_directory=True)
    settings = Settings(store=str(tmp_path / "accounts" / "current" / ".." / "store"))
    wacli = Wacli(settings, command=(sys.executable, str(FAKE_WACLI)))
    assert await wacli.store_dir() == os.path.realpath(tmp_path / "accounts" / "store")


# Transcription jobs


class Blocking(FakeTranscriber):
    """Holds every transcription open until `release` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.started, self.release = threading.Event(), threading.Event()

    def transcribe(self, path: Path) -> Transcript:
        self.calls.append(path)
        self.started.set()
        self.release.wait(10)
        return Transcript("done", "es", 1.0, "fake", "cpu")


def library_with(transcriber: FakeTranscriber) -> MediaLibrary:
    settings = Settings()
    return MediaLibrary(settings, Wacli(settings, command=(sys.executable, str(FAKE_WACLI))), transcriber)


async def transcribed(library: MediaLibrary, media: MediaFile) -> str:
    transcript = await library.transcribe(media)
    assert isinstance(transcript, Transcript)
    return transcript.text


def transcription_threads() -> int:
    return sum(thread.name == "wacli-mcp-transcribe" for thread in threading.enumerate())


async def test_retries_join_the_transcription_already_running() -> None:
    """Clients that time out and ask again must not start more transcriptions or more threads."""
    transcriber = Blocking()
    library = library_with(transcriber)
    media = await library.fetch(await library.wacli.store_dir(), JID, "VOICE1")
    results: list[str] = []

    async with anyio.create_task_group() as tg:
        for _ in range(5):
            with anyio.move_on_after(0.1):  # each attempt gives up while the transcription runs
                await library.transcribe(media)
        await anyio.to_thread.run_sync(transcriber.started.wait)
        assert transcription_threads() == 1

        async def retry() -> None:
            results.append(await transcribed(library, media))

        tg.start_soon(retry)
        await anyio.sleep(0.1)
        transcriber.release.set()

    assert results == ["done"]
    assert len(transcriber.calls) == 1
    assert library.transcript_path(media).is_file()


async def test_too_many_running_transcriptions_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("wacli_mcp.media.MAX_TRANSCRIPTION_JOBS", 1)
    transcriber = Blocking()
    library = library_with(transcriber)
    store = await library.wacli.store_dir()
    first, second = await library.fetch(store, JID, "VOICE1"), await library.fetch(store, JID, "VOICE2")
    with anyio.move_on_after(0.1):
        await library.transcribe(first)
    with pytest.raises(MediaError, match="already running"):
        await library.transcribe(second)
    transcriber.release.set()
    assert await transcribed(library, first) == "done"


async def test_failed_thread_start_releases_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    library = library_with(FakeTranscriber())
    media = await library.fetch(await library.wacli.store_dir(), JID, "VOICE1")

    def refuse(_thread: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", refuse)
        with pytest.raises(MediaError, match="could not start transcribing"):
            await library.transcribe(media)
    assert await transcribed(library, media) == "words from VOICE1"


# Status


async def test_status_reports_media_and_transcription(media_dir: Path) -> None:
    async with Client(make_server(transcriber=FakeTranscriber(reason=INSTALL_HINT))) as client:
        payload = json.loads(text_of(await client.call_tool("whatsapp_status", {})))
    assert payload["media_dir"] == str(media_dir.resolve())
    assert payload["transcription"] == {"available": False}
