"""WhisperTranscriber: install hints, cache tags, audio decoding and the CPU fallback.

The decode and import tests run only where the `transcribe` extra is installed, as in the transcription CI job.
"""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path
from typing import Any

import pytest

from wacli_mcp.settings import Settings
from wacli_mcp.transcription import INSTALL_HINT, TranscriptionError, WhisperTranscriber, decode_audio


def test_whisper_reports_how_to_install(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util

    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name, *a: None if name == "faster_whisper" else real_find_spec(name, *a)
    )
    transcriber = WhisperTranscriber(Settings())
    assert transcriber.unavailable_reason() == INSTALL_HINT
    status = transcriber.status()
    assert status["available"] is False and status["how_to_enable"] == INSTALL_HINT


def test_cache_tag_is_readable_and_exact() -> None:
    def tag(**overrides: Any) -> str:
        return WhisperTranscriber(Settings(**overrides)).cache_tag

    assert tag().startswith("large-v3-turbo-auto-")
    assert tag(transcribe_model="C:/models/my whisper", transcribe_language="es").startswith("my-whisper-es-")
    # Model paths that shorten to the same readable name still get different tags.
    assert tag(transcribe_model="C:/a/my whisper") != tag(transcribe_model="C:/b/my whisper")
    assert tag(transcribe_language="es") != tag()


def write_tone(path: Path, seconds: float) -> Path:
    rate = 44_100
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        frames = (int(8000 * math.sin(2 * math.pi * 440 * n / rate)) for n in range(int(rate * seconds)))
        wav.writeframes(b"".join(struct.pack("<hh", sample, sample) for sample in frames))
    return path


def test_decode_audio_resamples_to_16k_mono(tmp_path: Path) -> None:
    """Runs only where the `transcribe` extra is installed, as in the transcription CI job."""
    pytest.importorskip("av")
    pytest.importorskip("numpy")
    audio = decode_audio(write_tone(tmp_path / "tone.wav", 1.0))
    assert str(audio.dtype) == "float32"
    assert abs(len(audio) - 16_000) < 200
    assert 0.2 < float(abs(audio).max()) < 0.3


def test_decode_audio_refuses_long_recordings(tmp_path: Path) -> None:
    pytest.importorskip("av")
    pytest.importorskip("numpy")
    with pytest.raises(TranscriptionError, match="longer than"):
        decode_audio(write_tone(tmp_path / "tone.wav", 2.0), max_seconds=1.0)


def test_transcription_stack_imports() -> None:
    """Catches an extra whose native libraries install but don't load."""
    faster_whisper = pytest.importorskip("faster_whisper")
    ctranslate2 = pytest.importorskip("ctranslate2")
    assert ctranslate2.get_cuda_device_count() >= 0
    assert callable(faster_whisper.WhisperModel)


@pytest.mark.parametrize(
    ("error", "falls_back"),
    [("Library cublas64_12.dll is not found or cannot be loaded", True), ("unsupported sample format", False)],
)
def test_whisper_falls_back_to_cpu_only_for_gpu_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: str, falls_back: bool
) -> None:
    from types import SimpleNamespace

    from wacli_mcp import transcription

    created: list[str] = []

    class FakeModel:
        def __init__(self, _name: str, device: str, compute_type: str) -> None:
            self.device = device
            created.append(f"{device}/{compute_type}")

        def transcribe(
            self,
            _audio: Any,
            language: str | None,  # noqa: ARG002  # passed by name to WhisperModel.transcribe
            vad_filter: bool,  # noqa: ARG002  # passed by name to WhisperModel.transcribe
        ) -> Any:
            if self.device == "cuda":
                raise RuntimeError(error)
            return iter([SimpleNamespace(text=" hola ")]), SimpleNamespace(language="es", duration=3.04)

    real_import = transcription.importlib.import_module
    fake_module = SimpleNamespace(WhisperModel=FakeModel)
    monkeypatch.setattr(
        transcription.importlib,
        "import_module",
        lambda name, *a: fake_module if name == "faster_whisper" else real_import(name, *a),
    )
    monkeypatch.setattr(transcription, "decode_audio", lambda _path: [0.0] * 160)
    monkeypatch.setattr(transcription, "_cuda_device_count", lambda: 1)
    monkeypatch.setattr(transcription, "_expose_cuda_libraries", lambda: None)

    transcriber = WhisperTranscriber(Settings())
    if not falls_back:
        with pytest.raises(RuntimeError, match=error):
            transcriber.transcribe(tmp_path / "note.ogg")
        assert created == ["cuda/float16"]
        return
    transcript = transcriber.transcribe(tmp_path / "note.ogg")
    assert transcript.text == "hola" and transcript.device == "cpu" and transcript.duration_seconds == 3.0
    assert created == ["cuda/float16", "cpu/int8"]
    assert "cublas64_12.dll" in transcriber.status()["gpu_error"]
