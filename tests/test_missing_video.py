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


def fake_yt_dlp(*attempts: tuple[dict[str, str], int], error: str = STALLED):
    """Stand in for yt-dlp: each attempt leaves its files behind and exits with its code; the last one repeats.

    A file holding "full" is a finished video, so it is reported the way yt-dlp does with --print-to-file.
    """
    remaining = list(attempts)

    def run(args, cwd=None):
        files, returncode = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        for name, text in files.items():
            (Path(cwd) / name).write_text(text, encoding="utf-8")
            if text == "full":
                with Path(args[args.index("--print-to-file") + 2]).open("a", encoding="utf-8") as report:
                    report.write(f"{Path(cwd) / name}\n")
        return subprocess.CompletedProcess(args, returncode, "", error if returncode else "")

    return run


@pytest.fixture
def run_ingest(tmp_path, monkeypatch, capsys):
    def run(files, returncode, then=(), url=URL, error=STALLED):
        """`then` holds the (files, returncode) of later attempts; the warning lands in result["stderr"]."""
        monkeypatch.setenv("VIDEO_RESEARCH_INGEST_OUTPUT_DIR", str(tmp_path))
        monkeypatch.setattr(download, "which_required", lambda binary: binary)
        monkeypatch.setattr(download, "run_command_optional", fake_yt_dlp((files, returncode), *then, error=error))
        monkeypatch.setattr(sys, "argv", ["ingest.py", "--input", url])
        ingest.main()
        captured = capsys.readouterr()
        return {**batch_ingest.parse_ingest_output(captured.out), "stderr": captured.err}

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
        {"source.en.vtt": "WEBVTT\n\nSTYLE\n::cue { color: lime; }\n"},
        {"source.en.vtt": "WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:0\n\nNOTE\nmade by a tool\n"},
    ],
    ids=["no-captions", "empty-captions", "half-captions", "style-only", "header-and-note-only"],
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


def read_metadata(result):
    return json.loads(Path(result["metadata_path"]).read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "leak",
    [
        "https://cdn.example.invalid/media?token=SECRET123",
        "https://someone:SECRET123@cdn.example.invalid/media",
        "https://cdn.example.invalid/SECRET123/media.m3u8",
        "https%3A%2F%2Fcdn.example.invalid%2Fmedia%3Ftoken%3DSECRET123",
        "HTTPSConnectionPool(host='cdn.example.invalid', port=443) with url: /media?expires=1&x=SECRET123",
        r"https:\/\/cdn.example.invalid\/SECRET123",
        "'access_token': 'SECRET123'",
        'password: "two words SECRET123"',
        "Authorization: Bearer SECRET123",
        "Cookie: a=1; session=SECRET123",
    ],
    ids=["query", "userinfo", "path", "encoded", "no-scheme", "escaped", "field", "quoted", "bearer", "cookie"],
)
def test_download_error_hides_credentials_everywhere_it_is_reported(run_ingest, leak):
    error = f"WARNING: retrying {leak}\nERROR: HTTP Error 403: Forbidden for {leak}\n{STALLED}"
    result = run_ingest({"source.info.json": INFO, "source.en.vtt": CAPTIONS}, 1, error=error)

    reports = {
        "metadata.json": Path(result["metadata_path"]).read_text(encoding="utf-8"),
        "note.md": Path(result["note_path"]).read_text(encoding="utf-8"),
        "stderr": result["stderr"],
    }
    for where, text in reports.items():
        assert "SECRET123" not in text, where
        assert "HTTP Error 403: Forbidden" in text and "timed out" in text, where


def test_failed_run_hides_credentials_in_the_raised_error(run_ingest):
    with pytest.raises(RuntimeError, match="timed out") as raised:
        run_ingest({}, 1, error=f"ERROR: https://cdn.example.invalid/m?token=SECRET123 failed\n{STALLED}")
    assert "SECRET123" not in str(raised.value)


@pytest.mark.parametrize("urls", [("first", "second"), ("same", "same")], ids=["two-urls", "same-url-twice"])
def test_runs_in_the_same_second_do_not_share_a_folder(run_ingest, monkeypatch, urls):
    monkeypatch.setattr(ingest, "utc_timestamp_slug", lambda: "20261230-171500")
    first, second = ("https://example.invalid/videos/" + "x" * 55 + name for name in urls)
    kept = run_ingest({"source.info.json": INFO, "source.en.vtt": CAPTIONS}, 1, url=first)

    with pytest.raises(RuntimeError, match="timed out"):
        run_ingest({}, 1, url=second)

    assert read_metadata(kept)["source_url"] == first
    assert Path(kept["transcript_path"]).read_text(encoding="utf-8") == "Hello there\nSecond line"


@pytest.mark.parametrize("leftover", ["source.f136.mp4", "source.fdash-video=1.mp4", "source.temp.mp4"])
def test_leftover_track_is_not_the_video_after_a_retry_succeeds(run_ingest, monkeypatch, leftover):
    def must_not_run(path, *args):
        pytest.fail(f"unfinished file was used as the video: {path.name}")

    monkeypatch.setattr(ingest, "probe_media", must_not_run)
    monkeypatch.setattr(ingest, "extract_representative_frames", must_not_run)
    result = run_ingest({"source.info.json": INFO, "source.en.vtt": CAPTIONS, leftover: "half"}, 1, then=[({}, 0)])

    metadata = read_metadata(result)
    assert metadata["video_file_missing"] is True
    assert metadata["frames"] == []


def test_finished_video_is_used_when_a_leftover_track_is_beside_it(run_ingest, monkeypatch):
    probed = []
    media = {"duration_seconds": 5.0, "size_bytes": 4, "format_name": "webm"}
    monkeypatch.setattr(ingest, "probe_media", lambda path: probed.append(path.name) or media)
    monkeypatch.setattr(ingest, "extract_representative_frames", lambda path, frames_dir: [])
    run_ingest({"source.en.vtt": CAPTIONS, "source.f136.mp4": "half"}, 1, then=[({"source.webm": "full"}, 0)])

    assert probed == ["source.webm"]


@pytest.mark.parametrize("english", ["WEBVTT\n", "WEBVTT\n\nSTYLE\n::cue { color: lime; }\n"], ids=["header", "style"])
def test_english_track_without_words_does_not_hide_spanish_captions(run_ingest, english):
    spanish = CAPTIONS.replace("Hello there", "Hola").replace("Second line", "Segunda línea")
    result = run_ingest({"source.info.json": INFO, "source.en.vtt": english, "source.es.vtt": spanish}, 1)

    assert read_metadata(result)["subtitle_file"] == "source.es.vtt"
    assert Path(result["transcript_path"]).read_text(encoding="utf-8") == "Hola\nSegunda línea"


SIDECARS = ["source.jpg", "source.webp", "source.png", "source.description", "source.url"]


@pytest.mark.parametrize("sidecar", SIDECARS)
def test_file_saved_beside_the_captions_is_not_the_video(run_ingest, monkeypatch, sidecar):
    monkeypatch.setattr(ingest, "probe_media", lambda path: pytest.fail(f"used as the video: {path.name}"))
    result = run_ingest({"source.info.json": INFO, "source.en.vtt": CAPTIONS, sidecar: "not a video"}, 1, then=[({}, 0)])

    metadata = read_metadata(result)
    assert metadata["video_file_missing"] is True
    assert metadata["frames"] == []
    assert Path(result["transcript_path"]).read_text(encoding="utf-8") == "Hello there\nSecond line"


@pytest.fixture
def probed(monkeypatch):
    names = []
    media = {"duration_seconds": 5.0, "size_bytes": 4, "format_name": "x"}
    monkeypatch.setattr(ingest, "probe_media", lambda path: names.append(path.name) or media)
    monkeypatch.setattr(ingest, "extract_representative_frames", lambda path, frames_dir: [])
    return names


@pytest.mark.parametrize("sidecar", SIDECARS)
@pytest.mark.parametrize("video", ["source.mp4", "source.webm", "source.mkv", "source.unknown_video"])
def test_real_video_is_used_when_another_file_is_beside_it(run_ingest, probed, sidecar, video):
    result = run_ingest({"source.en.vtt": CAPTIONS, sidecar: "not a video"}, 1, then=[({video: "full"}, 0)])

    assert probed == [video]
    assert read_metadata(result)["video_file_missing"] is False


def test_file_reported_by_the_downloader_is_the_video(run_ingest, monkeypatch, probed):
    """The report wins over the names on disk, and leaves nothing extra in the run folder."""
    folders = []

    def run(args, cwd=None):
        when_and_field, report = args[args.index("--print-to-file") + 1 :][:2]
        assert when_and_field == "after_move:filepath"
        folders.append(Path(cwd))
        for name in ("source.jpg", "source.mp4", "source.newtype"):
            (Path(cwd) / name).write_text("x", encoding="utf-8")
        (Path(cwd) / "source.en.vtt").write_text(CAPTIONS, encoding="utf-8")
        (Path(cwd) / report).write_text(f"{Path(cwd) / 'source.newtype'}\n", encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(sys.modules[__name__], "fake_yt_dlp", lambda *attempts, error: run)
    run_ingest({}, 0)

    assert probed == ["source.newtype"]
    assert not (folders[0] / download.FINISHED_FILE_REPORT).exists()


@pytest.mark.parametrize("leftover", ["half", "full"], ids=["not-reported", "reported-by-the-failed-attempt"])
def test_video_from_a_failed_attempt_is_not_used_when_the_retry_names_no_file(run_ingest, probed, leftover):
    """With --no-part, an interrupted download sits under its final name."""
    result = run_ingest({"source.info.json": INFO, "source.en.vtt": CAPTIONS, "source.mp4": leftover}, 1, then=[({}, 0)])

    metadata = read_metadata(result)
    assert probed == []
    assert metadata["video_file_missing"] is True
    assert "no source video file was found" in metadata["video_error"]
    assert metadata["frames"] == []
    assert Path(result["transcript_path"]).read_text(encoding="utf-8") == "Hello there\nSecond line"


def test_video_from_a_failed_attempt_without_captions_is_an_error(run_ingest):
    with pytest.raises(RuntimeError, match="no source video file was found"):
        run_ingest({"source.mp4": "half"}, 1, then=[({}, 0)])


def test_video_named_by_the_retry_is_used_over_an_earlier_leftover(run_ingest, probed):
    result = run_ingest({"source.en.vtt": CAPTIONS, "source.mp4": "half"}, 1, then=[({"source.webm": "full"}, 0)])

    assert probed == ["source.webm"]
    assert read_metadata(result)["video_file_missing"] is False


def test_every_attempt_keeps_unfinished_downloads_under_another_name(tmp_path, monkeypatch):
    """Otherwise `--no-part --no-overwrites` in yt-dlp's own config makes a retry report half a video as finished."""
    calls = []
    monkeypatch.setattr(download, "run_command_optional", lambda args, cwd=None: calls.append(args) or fake_yt_dlp(({}, 1))(args, cwd))
    download.download_with_fallbacks(URL, str(tmp_path / "source.%(ext)s"), tmp_path)

    assert len(calls) == 3
    assert all("--part" in args for args in calls)
