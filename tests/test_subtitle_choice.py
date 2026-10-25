from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from download import pick_best_subtitle


def _names(*names: str) -> list[Path]:
    return [Path(f"source.{name}.vtt") for name in names]


def test_uploader_captions_beat_raw_auto_captions():
    # Warp, x-PK3yx_MJg: `en` was the uploader's track, `en-orig` the raw auto-captions.
    candidates = sorted(_names("en-en", "en-orig", "en"))

    picked = pick_best_subtitle(candidates, manual_languages=["en"])

    assert picked.name == "source.en.vtt"


def test_without_uploader_captions_the_original_track_still_wins():
    # `en` here is a machine translation of `en-orig`, so `en-orig` stays first.
    candidates = sorted(_names("en", "en-orig"))

    picked = pick_best_subtitle(candidates, manual_languages=[])

    assert picked.name == "source.en-orig.vtt"


def test_uploader_track_only_wins_within_its_language():
    # An uploaded Spanish translation must not replace an English video's own captions.
    candidates = sorted(_names("en-orig", "es"))

    picked = pick_best_subtitle(candidates, manual_languages=["es"])

    assert picked.name == "source.en-orig.vtt"


def test_uploader_spanish_beats_auto_spanish():
    candidates = sorted(_names("es-orig", "es"))

    picked = pick_best_subtitle(candidates, manual_languages=["es"])

    assert picked.name == "source.es.vtt"


def test_uploader_regional_english_is_matched():
    candidates = sorted(_names("en-orig", "en-US"))

    picked = pick_best_subtitle(candidates, manual_languages=["en-US"])

    assert picked.name == "source.en-US.vtt"


def test_no_candidates_returns_none():
    assert pick_best_subtitle([], manual_languages=["en"]) is None
