"""Video download / acquisition helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable
import json
import os
import shutil

from utils import ensure_dir, is_url, run_command_optional, slugify, which_required


def acquire_source(input_value: str, work_dir: Path) -> dict[str, Any]:
    if is_url(input_value):
        return download_video(input_value, work_dir)
    local_path = Path(input_value).expanduser().resolve()
    if not local_path.exists():
        raise FileNotFoundError(f"Local video file not found: {local_path}")
    ext = local_path.suffix or ".mp4"
    copied = work_dir / f"source{ext}"
    shutil.copy2(local_path, copied)
    return {
        "source_url": "",
        "source_file": str(local_path),
        "video_path": copied,
        "title": local_path.stem,
        "video_platform": "local",
        "channel_or_author": "",
        "subtitle_path": None,
        "download_metadata": {},
    }



def download_video(url: str, work_dir: Path) -> dict[str, Any]:
    which_required("yt-dlp")
    ensure_dir(work_dir)
    base = work_dir / "source"
    output_pattern = str(base) + ".%(ext)s"

    download_with_fallbacks(url, output_pattern, work_dir)

    video_candidates = [
        p for p in work_dir.iterdir() if p.is_file() and p.name.startswith("source.") and p.suffix != ".json"
    ]
    subtitle_candidates = sorted(
        [p for p in work_dir.iterdir() if p.is_file() and p.name.startswith("source.") and ".vtt" in p.name]
    )
    info_candidates = [p for p in work_dir.iterdir() if p.is_file() and p.name.startswith("source.") and p.suffix == ".json"]

    video_path = next((p for p in video_candidates if ".vtt" not in p.name), None)
    info_path = info_candidates[0] if info_candidates else None
    if video_path is None:
        raise RuntimeError("yt-dlp completed but no source video file was found")

    metadata = {}
    if info_path:
        metadata = json.loads(info_path.read_text(encoding="utf-8"))

    title = metadata.get("title") or slugify(url)
    channel = metadata.get("channel") or metadata.get("uploader") or ""
    platform = metadata.get("extractor_key") or metadata.get("extractor") or "other"

    return {
        "source_url": url,
        "source_file": "",
        "video_path": video_path,
        "title": title,
        "video_platform": str(platform).lower(),
        "channel_or_author": channel,
        "subtitle_path": pick_best_subtitle(subtitle_candidates, (metadata.get("subtitles") or {}).keys()),
        "download_metadata": metadata,
    }



def download_with_fallbacks(url: str, output_pattern: str, work_dir: Path) -> None:
    base_args = [
        "yt-dlp",
        "--no-playlist",
        "--write-info-json",
        # YouTube extraction now requires a JS runtime; only deno is enabled by
        # default and this machine has node. Without this, every attempt 403s.
        "--js-runtimes",
        os.getenv("VIDEO_RESEARCH_JS_RUNTIMES", "node"),
        # Frames only need a legible still, so cap the pull instead of grabbing
        # the 4K AV1 track on hour-long sources.
        "-f",
        os.getenv("VIDEO_RESEARCH_FORMAT", "b[height<=720]/bv*[height<=720]+ba/b"),
        "-o",
        output_pattern,
    ]
    # yt-dlp >= 2026.12.12 with yt-dlp-ejs serves full formats from its default
    # clients; tv_simply now needs a GVS PO token. Override only when asked.
    extractor_args = os.getenv("VIDEO_RESEARCH_EXTRACTOR_ARGS", "").strip()
    if extractor_args:
        base_args[1:1] = ["--extractor-args", extractor_args]

    primary_languages = os.getenv("VIDEO_RESEARCH_PRIMARY_SUBTITLE_LANGS", "en.*,en")
    fallback_languages = os.getenv("VIDEO_RESEARCH_FALLBACK_SUBTITLE_LANGS", "es.*,es")

    attempts = [
        [
            *base_args,
            "--write-auto-sub",
            "--write-sub",
            "--sub-langs",
            primary_languages,
            "--sub-format",
            "vtt",
            url,
        ],
        [
            *base_args,
            "--write-auto-sub",
            "--write-sub",
            "--sub-langs",
            fallback_languages,
            "--sub-format",
            "vtt",
            url,
        ],
        [*base_args, url],
    ]

    last_error = ""
    for args in attempts:
        result = run_command_optional(args, cwd=work_dir)
        if result.returncode == 0:
            return
        last_error = (result.stderr or result.stdout or "").strip()

    raise RuntimeError(f"yt-dlp failed after fallback attempts: {last_error}")



def pick_best_subtitle(candidates: list[Path], manual_languages: Iterable[str] = ()) -> Path | None:
    if not candidates:
        return None

    # yt-dlp lists uploader captions under `subtitles` and machine ones under
    # `automatic_captions`; the file names don't say which is which. An uploaded
    # track beats the raw `-orig` auto-captions, but only within its own language.
    manual = set(manual_languages)
    for language in ("en", "es"):
        match = next(
            (p for p in candidates if subtitle_language(p) in manual and subtitle_language(p).split("-")[0] == language),
            None,
        )
        if match:
            return match
        match = next((p for p in candidates if f".{language}-orig." in p.name), None)
        if match:
            return match
        match = next((p for p in candidates if f".{language}." in p.name), None)
        if match:
            return match
    return candidates[0]


def subtitle_language(path: Path) -> str:
    # source.en-orig.vtt -> en-orig
    return path.name[len("source."):-len(path.suffix)] if path.name.startswith("source.") else path.stem
