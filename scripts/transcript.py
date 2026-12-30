"""Subtitle/transcript helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
import importlib.util
import os

from utils import clean_vtt_text, run_command_optional, which_required

try:
    from faster_whisper import WhisperModel
except Exception:  # pragma: no cover - optional dependency
    WhisperModel = None  # type: ignore[assignment]

try:
    from openai import OpenAI
except Exception:  # pragma: no cover - optional dependency
    OpenAI = None  # type: ignore[assignment]


DEFAULT_LOCAL_MODEL = "base"
DEFAULT_GPU_MODEL = "large-v3-turbo"
DEFAULT_DEVICE = "auto"
DEFAULT_COMPUTE_TYPE = "int8"
DEFAULT_GPU_COMPUTE_TYPE = "float16"


@dataclass
class LocalTranscript:
    text: str = ""
    segments: list[tuple[float, float, str]] = field(default_factory=list)
    model: str = ""
    device: str = ""
    errors: list[str] = field(default_factory=list)


def build_transcript(video_path: Path | None, subtitle_path: Path | None, work_dir: Path) -> dict[str, Any]:
    transcript_vtt = work_dir / "transcript.vtt"
    transcript_txt = work_dir / "transcript.txt"

    if subtitle_path and subtitle_path.exists():
        raw = subtitle_path.read_text(encoding="utf-8", errors="ignore")
        transcript_vtt.write_text(raw, encoding="utf-8")
        cleaned = clean_vtt_text(raw)
        transcript_txt.write_text(cleaned, encoding="utf-8")
        return {
            "transcript_text": cleaned,
            "transcript_source": "subtitles",
            "transcript_path": transcript_txt,
            "transcript_errors": [],
        }

    audio_path = work_dir / "audio.mp3"
    extracted = extract_audio(video_path, audio_path)
    if not extracted:
        transcript_txt.write_text("", encoding="utf-8")
        return {
            "transcript_text": "",
            "transcript_source": "none",
            "transcript_path": transcript_txt,
            "transcript_errors": ["ffmpeg could not extract audio"],
        }

    backend = resolve_transcriber_backend()
    transcript_text = ""
    transcript_source = "audio-extracted-no-transcriber-configured"
    errors: list[str] = []

    local_enabled = backend in {"auto", "local"}
    api_enabled = backend in {"auto", "openai"}

    if local_enabled:
        local = transcribe_with_faster_whisper(audio_path)
        transcript_text = local.text
        errors.extend(local.errors)
        if transcript_text:
            transcript_source = f"faster-whisper:{local.model}@{local.device}"
            transcript_vtt.write_text(segments_to_vtt(local.segments), encoding="utf-8")
        elif WhisperModel is not None:
            transcript_source = "local-transcriber-no-result"

    if not transcript_text and api_enabled:
        transcript_text = transcribe_with_openai_compatible(audio_path)
        if transcript_text:
            transcript_source = "openai-compatible-api"
        elif api_transcriber_configured():
            transcript_source = "api-transcriber-no-result"

    if backend == "none":
        transcript_source = "transcription-disabled"

    transcript_txt.write_text(transcript_text, encoding="utf-8")
    return {
        "transcript_text": transcript_text,
        "transcript_source": transcript_source,
        "transcript_path": transcript_txt,
        "transcript_errors": errors,
    }



def resolve_transcriber_backend() -> str:
    configured = os.getenv("VIDEO_RESEARCH_TRANSCRIBER", "auto").strip().lower()
    if configured in {"auto", "local", "openai", "none"}:
        return configured
    return "auto"



def api_transcriber_configured() -> bool:
    return bool((os.getenv("OPENAI_API_KEY") or os.getenv("GROQ_API_KEY")) and OpenAI is not None)



def env_value(name: str) -> str:
    return os.getenv(name, "").strip()



def local_attempts() -> list[tuple[str, str, str]]:
    """(model, device, compute_type) to try in order.

    `auto` tries CUDA first with a larger model, then CPU with the small one. An explicit
    model or compute type applies to every attempt; float16 is never sent to the CPU.
    """
    requested = (env_value("VIDEO_RESEARCH_WHISPER_DEVICE") or DEFAULT_DEVICE).lower()
    model = env_value("VIDEO_RESEARCH_WHISPER_MODEL")
    compute = env_value("VIDEO_RESEARCH_WHISPER_COMPUTE_TYPE")
    cpu_compute = compute if compute and "float16" not in compute else DEFAULT_COMPUTE_TYPE
    cpu = (model or DEFAULT_LOCAL_MODEL, "cpu", cpu_compute)

    if requested == "cpu":
        return [cpu]

    register_nvidia_dll_dirs()
    if requested == "auto" and cuda_device_count() == 0:
        return [cpu]

    gpu = (model or DEFAULT_GPU_MODEL, "cuda", compute or DEFAULT_GPU_COMPUTE_TYPE)
    return [gpu] if requested == "cuda" else [gpu, cpu]



def transcribe_with_faster_whisper(audio_path: Path) -> LocalTranscript:
    if WhisperModel is None:
        return LocalTranscript(errors=["faster-whisper is not installed"])

    errors: list[str] = []
    for model_name, device, compute_type in local_attempts():
        label = f"{model_name}@{device}"
        try:
            model = WhisperModel(model_name, device=device, compute_type=compute_type)
            segments, _info = model.transcribe(str(audio_path))
            # Segments are lazy: a missing CUDA library only raises here, mid-iteration.
            kept = [(seg.start, seg.end, seg.text.strip()) for seg in segments if seg.text.strip()]
        except Exception as exc:
            errors.append(f"{label}: {type(exc).__name__}: {exc}")
            continue
        if not kept:
            # Silence transcribes to nothing on any device; retrying would only repeat it.
            errors.append(f"{label}: no speech segments")
            return LocalTranscript(errors=errors)
        text = "\n".join(line for _start, _end, line in kept)
        return LocalTranscript(text=text, segments=kept, model=model_name, device=device, errors=errors)

    return LocalTranscript(errors=errors)



def cuda_device_count() -> int:
    try:
        import ctranslate2

        return ctranslate2.get_cuda_device_count()
    except Exception:
        return 0



def nvidia_package_roots() -> list[Path]:
    spec = importlib.util.find_spec("nvidia")
    if spec is None or not spec.submodule_search_locations:
        return []
    return [Path(location) for location in spec.submodule_search_locations]



def register_nvidia_dll_dirs() -> list[str]:
    """Put the pip `nvidia-*-cu12` wheel DLLs on PATH so CTranslate2 can load cuBLAS/cuDNN.

    Windows only. `os.add_dll_directory` is not enough: CTranslate2 resolves these
    libraries through PATH, so without this the GPU path fails on a machine that has them.
    """
    if os.name != "nt":
        return []
    current = os.environ.get("PATH", "").split(os.pathsep)
    added = [
        str(bin_dir)
        for root in nvidia_package_roots()
        for bin_dir in sorted(root.glob("*/bin"))
        if bin_dir.is_dir() and str(bin_dir) not in current
    ]
    if added:
        os.environ["PATH"] = os.pathsep.join(added + [entry for entry in current if entry])
    return added



def format_vtt_timestamp(seconds: float) -> str:
    millis = int(round(seconds * 1000))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    secs, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}"



def segments_to_vtt(segments: list[tuple[float, float, str]]) -> str:
    cues = [
        f"{format_vtt_timestamp(start)} --> {format_vtt_timestamp(end)}\n{text}"
        for start, end, text in segments
    ]
    return "WEBVTT\n\n" + "\n\n".join(cues) + "\n"



def transcribe_with_openai_compatible(audio_path: Path) -> str:
    api_key = os.getenv("OPENAI_API_KEY") or os.getenv("GROQ_API_KEY")
    if not api_key or OpenAI is None:
        return ""

    base_url = os.getenv("VIDEO_RESEARCH_TRANSCRIBE_BASE_URL", "").strip() or None
    model = os.getenv("VIDEO_RESEARCH_OPENAI_TRANSCRIBE_MODEL", "whisper-1").strip() or "whisper-1"

    try:
        client = OpenAI(api_key=api_key, base_url=base_url)
        with audio_path.open("rb") as audio_file:
            transcript = client.audio.transcriptions.create(
                model=model,
                file=audio_file,
            )
        text = getattr(transcript, "text", "")
        return (text or "").strip()
    except Exception:
        return ""



def extract_audio(video_path: Path, audio_path: Path) -> bool:
    which_required("ffmpeg")
    result = run_command_optional(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(video_path),
            "-vn",
            "-acodec",
            "libmp3lame",
            str(audio_path),
        ]
    )
    return result.returncode == 0 and audio_path.exists()
