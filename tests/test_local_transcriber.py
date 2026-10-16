from pathlib import Path
from types import SimpleNamespace
import os
import sys

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import transcript
from analysis import parse_vtt_cues


def segment(start, end, text):
    return SimpleNamespace(start=start, end=end, text=text)


class FakeWhisperModel:
    """Records each construction; a device listed in `failing` raises while
    segments are consumed, which is where CTranslate2 reports a missing cuBLAS."""

    calls: list[tuple[str, str, str]] = []
    failing: set[str] = set()
    result: list = []

    def __init__(self, model_name, device, compute_type):
        self.model_name = model_name
        self.device = device
        FakeWhisperModel.calls.append((model_name, device, compute_type))

    def transcribe(self, _audio_path):
        def generate():
            if self.device in FakeWhisperModel.failing:
                raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
            yield from FakeWhisperModel.result

        return generate(), None


def install_fake(monkeypatch, *, failing=(), result=None, cuda_devices=1):
    FakeWhisperModel.calls = []
    FakeWhisperModel.failing = set(failing)
    FakeWhisperModel.result = result if result is not None else [segment(0.0, 2.5, " Hello "), segment(65.2, 70.0, "World")]
    monkeypatch.setattr(transcript, "WhisperModel", FakeWhisperModel)
    monkeypatch.setattr(transcript, "cuda_device_count", lambda: cuda_devices)
    monkeypatch.setattr(transcript, "register_nvidia_dll_dirs", lambda: [])
    for name in ("VIDEO_RESEARCH_WHISPER_MODEL", "VIDEO_RESEARCH_WHISPER_DEVICE", "VIDEO_RESEARCH_WHISPER_COMPUTE_TYPE"):
        monkeypatch.delenv(name, raising=False)


def test_auto_uses_gpu_model_when_cuda_works(monkeypatch, tmp_path):
    install_fake(monkeypatch)

    result = transcript.transcribe_with_faster_whisper(tmp_path / "audio.mp3")

    assert FakeWhisperModel.calls == [("large-v3-turbo", "cuda", "float16")]
    assert result.text == "Hello\nWorld"
    assert (result.model, result.device) == ("large-v3-turbo", "cuda")
    assert result.errors == []


def test_auto_falls_back_to_cpu_and_keeps_the_cuda_error(monkeypatch, tmp_path):
    install_fake(monkeypatch, failing={"cuda"})

    result = transcript.transcribe_with_faster_whisper(tmp_path / "audio.mp3")

    assert FakeWhisperModel.calls == [("large-v3-turbo", "cuda", "float16"), ("base", "cpu", "int8")]
    assert result.text == "Hello\nWorld"
    assert result.device == "cpu"
    assert len(result.errors) == 1
    assert "large-v3-turbo@cuda" in result.errors[0]
    assert "cublas64_12.dll" in result.errors[0]


def test_auto_without_cuda_goes_straight_to_cpu(monkeypatch, tmp_path):
    install_fake(monkeypatch, cuda_devices=0)

    result = transcript.transcribe_with_faster_whisper(tmp_path / "audio.mp3")

    assert FakeWhisperModel.calls == [("base", "cpu", "int8")]
    assert result.device == "cpu"


def test_explicit_cuda_does_not_silently_fall_back(monkeypatch, tmp_path):
    install_fake(monkeypatch, failing={"cuda"})
    monkeypatch.setenv("VIDEO_RESEARCH_WHISPER_DEVICE", "cuda")

    result = transcript.transcribe_with_faster_whisper(tmp_path / "audio.mp3")

    assert [call[1] for call in FakeWhisperModel.calls] == ["cuda"]
    assert result.text == ""
    assert "cublas64_12.dll" in result.errors[0]


def test_explicit_model_and_compute_type_win(monkeypatch, tmp_path):
    install_fake(monkeypatch)
    monkeypatch.setenv("VIDEO_RESEARCH_WHISPER_MODEL", "large-v3")
    monkeypatch.setenv("VIDEO_RESEARCH_WHISPER_COMPUTE_TYPE", "int8_float16")

    transcript.transcribe_with_faster_whisper(tmp_path / "audio.mp3")

    assert FakeWhisperModel.calls == [("large-v3", "cuda", "int8_float16")]


def test_silent_audio_is_not_retried_on_cpu(monkeypatch, tmp_path):
    install_fake(monkeypatch, result=[])

    result = transcript.transcribe_with_faster_whisper(tmp_path / "audio.mp3")

    assert len(FakeWhisperModel.calls) == 1
    assert result.text == ""
    assert result.errors == ["large-v3-turbo@cuda: no speech segments"]


def test_missing_faster_whisper_is_reported(monkeypatch, tmp_path):
    monkeypatch.setattr(transcript, "WhisperModel", None)

    result = transcript.transcribe_with_faster_whisper(tmp_path / "audio.mp3")

    assert result.text == ""
    assert result.errors == ["faster-whisper is not installed"]


def test_build_transcript_writes_timed_vtt_and_reports_errors(monkeypatch, tmp_path):
    install_fake(monkeypatch, failing={"cuda"})
    monkeypatch.setenv("VIDEO_RESEARCH_TRANSCRIBER", "local")
    monkeypatch.setattr(transcript, "extract_audio", lambda _video, audio: audio.write_bytes(b"") or True)

    result = transcript.build_transcript(tmp_path / "video.mp4", None, tmp_path)

    assert result["transcript_source"] == "faster-whisper:base@cpu"
    assert (tmp_path / "transcript.txt").read_text(encoding="utf-8") == "Hello\nWorld"
    assert "cublas64_12.dll" in result["transcript_errors"][0]
    cues = parse_vtt_cues(tmp_path / "transcript.vtt")
    assert [(cue["start_seconds"], cue["text"]) for cue in cues] == [(0, "Hello"), (65, "World")]


def test_build_transcript_marks_total_failure(monkeypatch, tmp_path):
    install_fake(monkeypatch, failing={"cuda", "cpu"})
    monkeypatch.setenv("VIDEO_RESEARCH_TRANSCRIBER", "local")
    monkeypatch.setattr(transcript, "extract_audio", lambda _video, audio: audio.write_bytes(b"") or True)

    result = transcript.build_transcript(tmp_path / "video.mp4", None, tmp_path)

    assert result["transcript_source"] == "local-transcriber-no-result"
    assert len(result["transcript_errors"]) == 2
    assert not (tmp_path / "transcript.vtt").exists()


def test_format_vtt_timestamp():
    assert transcript.format_vtt_timestamp(3725.5) == "01:02:05.500"


def test_register_nvidia_dll_dirs_prepends_wheel_bins(monkeypatch, tmp_path):
    for package in ("cublas", "cudnn"):
        (tmp_path / "nvidia" / package / "bin").mkdir(parents=True)
    (tmp_path / "nvidia" / "no_bin_here").mkdir()
    monkeypatch.setattr(transcript.os, "name", "nt")
    monkeypatch.setattr(transcript, "nvidia_package_roots", lambda: [tmp_path / "nvidia"])
    monkeypatch.setenv("PATH", "C:\\existing")

    added = transcript.register_nvidia_dll_dirs()

    expected = [str(tmp_path / "nvidia" / "cublas" / "bin"), str(tmp_path / "nvidia" / "cudnn" / "bin")]
    assert added == expected
    assert os.environ["PATH"].split(os.pathsep) == expected + ["C:\\existing"]
    assert transcript.register_nvidia_dll_dirs() == []


def test_register_nvidia_dll_dirs_is_a_no_op_off_windows(monkeypatch):
    monkeypatch.setattr(transcript.os, "name", "posix")

    assert transcript.register_nvidia_dll_dirs() == []
