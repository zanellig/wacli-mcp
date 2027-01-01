"""The shared transcription service, run as a real background process with a fake model."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Iterator
from multiprocessing import AuthenticationError
from multiprocessing.connection import Client
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from wacli_mcp.settings import Settings
from wacli_mcp.transcription import Transcript
from wacli_mcp.transcription_service import PROTOCOL, ServiceAddress, SharedTranscriber

from support import FakeTranscriber

FAKE_SERVICE = Path(__file__).with_name("fake_transcription_service.py")


@pytest.fixture
def sessions() -> Iterator[list[SharedTranscriber]]:
    """Session clients created by a test. The service they share is stopped afterwards."""
    created: list[SharedTranscriber] = []
    yield created
    if created:
        created[0].stop_service()


def session(sessions: list[SharedTranscriber], **overrides: Any) -> SharedTranscriber:
    client = SharedTranscriber(
        Settings(**overrides), service_command=[sys.executable, str(FAKE_SERVICE)], start_timeout=20
    )
    sessions.append(client)
    return client


def audio(tmp_path: Path, name: str) -> Path:
    path = tmp_path / f"{name}.ogg"
    path.write_bytes(b"OggS fake")
    return path


def service_folder(media_dir: Path) -> Path:
    return media_dir / ".transcriber"


def events(media_dir: Path) -> list[str]:
    log = service_folder(media_dir) / "events.log"
    if not log.exists():
        return []
    return [line.split(" ", 1)[1] for line in log.read_text(encoding="utf-8").splitlines()]


def service_pid(client: SharedTranscriber) -> int | None:
    service = client.status()["service"]
    return service["pid"] if isinstance(service, dict) else None


def test_sessions_share_one_service_and_one_model(
    sessions: list[SharedTranscriber], media_dir: Path, tmp_path: Path
) -> None:
    first, second = session(sessions), session(sessions)
    assert first.transcribe(audio(tmp_path, "one")).text == "shared words from one"
    assert second.transcribe(audio(tmp_path, "two")).text == "shared words from two"
    assert [e for e in events(media_dir) if e.startswith("load")] == ["load large-v3-turbo"]
    assert service_pid(first) == service_pid(second) is not None


def test_a_file_asked_for_by_two_sessions_is_transcribed_once(
    sessions: list[SharedTranscriber], media_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_SERVICE_DELAY", "1.5")
    path = audio(tmp_path, "same")
    session(sessions).transcribe(audio(tmp_path, "warm-up"))  # start the service before racing
    results: list[Transcript] = []
    threads = [
        threading.Thread(target=lambda client=client: results.append(client.transcribe(path)))
        for client in (session(sessions), session(sessions))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert [r.text for r in results] == ["shared words from same"] * 2
    assert events(media_dir).count("transcribe same.ogg") == 1


def test_an_idle_service_exits_and_the_next_request_restarts_it(
    sessions: list[SharedTranscriber], media_dir: Path, tmp_path: Path
) -> None:
    client = session(sessions, transcribe_idle_minutes=0.02)  # 1.2 s
    client.transcribe(audio(tmp_path, "one"))
    first_pid = service_pid(client)
    deadline = time.monotonic() + 20
    while service_pid(client) is not None and time.monotonic() < deadline:
        time.sleep(0.3)
    assert service_pid(client) is None, "the service should exit when idle, freeing the model"
    client.transcribe(audio(tmp_path, "two"))
    assert service_pid(client) not in {None, first_pid}
    assert [e for e in events(media_dir) if e.startswith("load")] == ["load large-v3-turbo"] * 2


def test_a_session_falls_back_to_its_own_model_when_the_service_cannot_start(tmp_path: Path) -> None:
    fallback = FakeTranscriber(text="local words")
    client = SharedTranscriber(
        Settings(),
        service_command=[sys.executable, "-c", "raise SystemExit(3)"],
        fallback=fallback,
        start_timeout=1,
    )
    assert client.transcribe(audio(tmp_path, "one")).text == "local words"
    status = client.status()
    assert "did not start" in status["service_error"]
    assert status["service"].startswith("not running")


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows opens a window for a console")
def test_the_service_opens_no_console_window(media_dir: Path, tmp_path: Path) -> None:
    """A venv's `python.exe` starts another one, which gets a window of its own if the first has no console."""
    # The parent is not the venv's Python and the child asks for a hidden window, so a failure shows none either.
    child = "import ctypes; print(ctypes.windll.kernel32.GetConsoleWindow())"
    parent = (
        "import subprocess as s, sys; "
        "hidden = s.STARTUPINFO(dwFlags=s.STARTF_USESHOWWINDOW, wShowWindow=s.SW_HIDE); "
        f"print(s.check_output([sys.executable, '-c', {child!r}], startupinfo=hidden, text=True))"
    )
    client = SharedTranscriber(
        Settings(),
        service_command=[str(Path(sys.base_prefix) / "python.exe"), "-c", parent],
        fallback=FakeTranscriber(),
        start_timeout=0.1,
    )
    client.transcribe(audio(tmp_path, "one"))
    log = ServiceAddress.for_folder(service_folder(media_dir)).log_file
    deadline = time.monotonic() + 20
    while not log.read_text() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert log.read_text().strip() == "0", "the console of a process that the service starts has a window"


def test_only_holders_of_the_key_can_talk_to_the_service(
    sessions: list[SharedTranscriber], media_dir: Path, tmp_path: Path
) -> None:
    client = session(sessions)
    client.transcribe(audio(tmp_path, "one"))
    where = ServiceAddress.for_folder(service_folder(media_dir))
    with pytest.raises((AuthenticationError, EOFError, ConnectionError)):
        Client(where.address, family=where.family, authkey=b"not the key")

    with Client(where.address, family=where.family, authkey=where.key()) as connection:
        connection.send_bytes(json.dumps({"protocol": PROTOCOL + 1, "op": "status"}).encode())
        response = json.loads(connection.recv_bytes())
    assert response["ok"] is False and "protocol" in response["error"]


def test_the_server_shares_transcription_by_default() -> None:
    from support import make_server

    for shared in (True, False):
        server = make_server(transcribe_shared=shared)
        assert server is not None
    assert isinstance(SharedTranscriber(Settings()).status()["service"], str)


def test_a_service_from_another_version_is_not_used(sessions: list[SharedTranscriber], tmp_path: Path) -> None:
    client = session(sessions)
    client.transcribe(audio(tmp_path, "one"))
    newer = SharedTranscriber(
        Settings(),
        service_command=[sys.executable, str(FAKE_SERVICE)],
        fallback=FakeTranscriber(text="local words"),
    )
    with patch("wacli_mcp.transcription_service.PROTOCOL", PROTOCOL + 1):
        assert newer.transcribe(audio(tmp_path, "two")).text == "local words"
        assert "protocol" in newer.status()["service_error"]


def test_a_service_exiting_during_the_handshake_counts_as_not_running(
    sessions: list[SharedTranscriber], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An idle service can exit just as a session connects, which ends the handshake with EOFError."""
    client = session(sessions)
    client.transcribe(audio(tmp_path, "one"))
    real_connect = ServiceAddress.connect
    drops = [1]

    def dropped_once(self: ServiceAddress) -> Any:
        if drops:
            drops.pop()
            raise EOFError
        return real_connect(self)

    monkeypatch.setattr(ServiceAddress, "connect", dropped_once)
    assert client.transcribe(audio(tmp_path, "two")).text == "shared words from two"
    # Undone here, or `sessions` couldn't reach the service to stop it.
    with monkeypatch.context() as patched:
        patched.setattr(ServiceAddress, "connect", lambda _address: (_ for _ in ()).throw(EOFError()))
        assert client.status()["service"].startswith("not running")
