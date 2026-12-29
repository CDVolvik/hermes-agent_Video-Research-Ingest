import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import batch_ingest
import download
import ingest

URL = "https://www.youtube.com/watch?v=example"
CAPTIONS = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello there\n\n00:00:02.000 --> 00:00:03.000\nSecond line\n"
STALLED = "ERROR: [download] Got error: The read operation timed out. Giving up after 10 retries"


def fake_yt_dlp(files: dict[str, str], returncode: int):
    """Stand in for yt-dlp: leave these files behind and exit with this code."""

    def run(args, cwd=None):
        for name, text in files.items():
            (Path(cwd) / name).write_text(text, encoding="utf-8")
        return subprocess.CompletedProcess(args, returncode, "", STALLED if returncode else "")

    return run


@pytest.fixture
def run_ingest(tmp_path, monkeypatch, capsys):
    def run(files, returncode):
        monkeypatch.setenv("VIDEO_RESEARCH_INGEST_OUTPUT_DIR", str(tmp_path))
        monkeypatch.setattr(download, "which_required", lambda binary: binary)
        monkeypatch.setattr(download, "run_command_optional", fake_yt_dlp(files, returncode))
        monkeypatch.setattr(sys, "argv", ["ingest.py", "--input", URL])
        ingest.main()
        return batch_ingest.parse_ingest_output(capsys.readouterr().out)

    return run


INFO = json.dumps({"title": "Stalled video", "duration": 754, "channel": "Someone", "extractor_key": "Youtube"})


@pytest.mark.parametrize("leftover", ["source.mp4.part", "source.f136.mp4"])
def test_failed_video_download_still_builds_transcript_and_metadata(run_ingest, leftover):
    result = run_ingest({"source.info.json": INFO, "source.en-orig.vtt": CAPTIONS, leftover: "half"}, 1)

    metadata = json.loads(Path(result["metadata_path"]).read_text(encoding="utf-8"))
    assert Path(result["transcript_path"]).read_text(encoding="utf-8") == "Hello there\nSecond line"
    assert metadata["video_file_missing"] is True
    assert "timed out" in metadata["video_error"]
    assert metadata["title"] == "Stalled video"
    assert metadata["duration"] == "00:12:34"
    assert metadata["transcript_source"] == "subtitles"
    assert metadata["subtitle_file"] == "source.en-orig.vtt"
    assert metadata["frames"] == []
    assert "video file is missing" in Path(result["note_path"]).read_text(encoding="utf-8")

    index = batch_ingest.build_batch_index(batch_name="b", entries=[batch_ingest.load_entry(result)])
    assert "Video file: missing" in index


def test_success_without_a_finished_video_file_uses_captions(run_ingest):
    result = run_ingest({"source.info.json": INFO, "source.en.vtt": CAPTIONS, "source.mp4.part": "half"}, 0)

    assert json.loads(Path(result["metadata_path"]).read_text(encoding="utf-8"))["video_file_missing"] is True


@pytest.mark.parametrize(
    "files",
    [
        {"source.mp4.part": "half"},
        {"source.en.vtt": "WEBVTT\n", "source.mp4.part": "half"},
        {"source.en.vtt.part": CAPTIONS, "source.mp4.part": "half"},
    ],
    ids=["no-captions", "empty-captions", "half-captions"],
)
def test_failed_download_without_usable_captions_still_fails(run_ingest, files):
    with pytest.raises(RuntimeError, match="timed out"):
        run_ingest(files, 1)


def test_finished_download_is_not_marked_missing(run_ingest, monkeypatch):
    media = {"duration_seconds": 5.0, "size_bytes": 4, "format_name": "mp4"}
    monkeypatch.setattr(ingest, "probe_media", lambda path: media)
    monkeypatch.setattr(ingest, "extract_representative_frames", lambda path, frames_dir: [])

    result = run_ingest({"source.info.json": INFO, "source.en.vtt": CAPTIONS, "source.mp4": "full"}, 0)

    metadata = json.loads(Path(result["metadata_path"]).read_text(encoding="utf-8"))
    assert metadata["video_file_missing"] is False
    assert metadata["video_error"] == ""
    assert metadata["duration_seconds"] == 5.0
