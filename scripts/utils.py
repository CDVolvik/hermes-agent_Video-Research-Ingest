"""Utility helpers for video-research-ingest."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
from typing import Any


ROOT_DIR = Path(__file__).resolve().parents[1]
TEMPLATES_DIR = ROOT_DIR / "templates"


def slugify(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-") or "untitled-video"


def get_output_dir() -> Path:
    configured = os.getenv("VIDEO_RESEARCH_INGEST_OUTPUT_DIR", str(ROOT_DIR / "output"))
    return Path(configured).expanduser().resolve()


def get_obsidian_vault_path() -> Path | None:
    configured = os.getenv("OBSIDIAN_VAULT_PATH", "").strip()
    if not configured:
        return None
    return Path(configured).expanduser().resolve()


def get_obsidian_subfolder() -> str:
    return os.getenv(
        "VIDEO_RESEARCH_INGEST_SUBFOLDER",
        "Research/Video Research Ingest",
    ).strip("/")


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def create_run_dir(root: Path, name: str) -> Path:
    """Create a folder no other run uses; a taken name gets -2, -3 and so on."""
    ensure_dir(root)
    attempt = 1
    while True:
        path = root / (name if attempt == 1 else f"{name}-{attempt}")
        try:
            path.mkdir()
            return path
        except FileExistsError:
            attempt += 1


def utc_today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def utc_timestamp_slug() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def which_required(binary: str) -> str:
    resolved = shutil.which(binary)
    if not resolved:
        raise RuntimeError(f"Required binary not found: {binary}")
    return resolved


def run_command(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=True,
        check=True,
    )


def run_command_optional(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=True,
        check=False,
    )


def load_template(name: str = "default-video-note.md") -> str:
    return (TEMPLATES_DIR / name).read_text(encoding="utf-8")


def render_template(template: str, context: dict[str, Any]) -> str:
    rendered = template
    for key, value in context.items():
        rendered = rendered.replace(f"{{{{ {key} }}}}", str(value))
    return rendered


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def is_url(value: str) -> bool:
    return value.startswith("http://") or value.startswith("https://")


def seconds_to_hhmmss(seconds: float | int | None) -> str:
    total = int(round(float(seconds or 0)))
    hours = total // 3600
    minutes = (total % 3600) // 60
    secs = total % 60
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def probe_media(path: Path) -> dict[str, Any]:
    which_required("ffprobe")
    result = run_command(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-print_format",
            "json",
            str(path),
        ]
    )
    data = json.loads(result.stdout)
    fmt = data.get("format", {})
    return {
        "duration_seconds": float(fmt.get("duration") or 0),
        "size_bytes": int(fmt.get("size") or 0),
        "format_name": fmt.get("format_name", ""),
        "streams": data.get("streams", []),
    }


def clean_vtt_text(raw: str) -> str:
    """Return only the words shown on screen: the lines under a cue's `-->` timing."""
    lines: list[str] = []
    last_line = ""
    in_cue = False
    for line in raw.splitlines():
        # Only a truly empty line ends a cue; YouTube puts a lone space inside cues.
        if not line:
            in_cue = False
            continue
        if "-->" in line:
            in_cue = True
            continue
        stripped = line.strip()
        if not in_cue or re.match(r"^\d+$", stripped):
            continue
        stripped = re.sub(r"<[^>]+>", "", stripped)
        stripped = re.sub(r"\[[^\]]+\]", "", stripped)
        stripped = re.sub(r"\s+", " ", stripped).strip()
        if stripped and stripped != last_line:
            lines.append(stripped)
            last_line = stripped
    return "\n".join(lines)


SECRET_PATTERNS = [
    # Any link, whole: credentials also sit in the user part and the path.
    r"(?<![a-z0-9+.-])[a-z0-9+.-]*(?::|%3a)(?:\\?/|%2f){2}\S+",
    # A link without its scheme, or just its path and query.
    r"(?<!\S)[^\s?]*\?[^\s=]*=\S*",
    # Headers whose whole value is private.
    r"\b(?:authorization|cookie)\b[\"']?\s*[:=].*",
    r"\bbearer\s+\S+",
    # token=..., "api_key": "...", signature: ...
    r"(?<![\w-])[\w-]*(?:token|api[_-]?key|secret|passw(?:or)?d|signature|\bsig|credentials?|session(?:[_-]?id)?)"
    r"[\"']?\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|\S+)",
]


def redact_secrets(text: str) -> str:
    """Remove links and credentials from a tool's error text so it can be saved or printed."""
    for pattern in SECRET_PATTERNS:
        text = re.sub(pattern, "[removed]", text, flags=re.IGNORECASE)
    return text
