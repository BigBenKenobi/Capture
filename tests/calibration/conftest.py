"""Fixtures for the calibration tests: generated clips with known answers.

Clips are small (quarter PAL) so the suite stays quick; the analysis is resolution-independent.
"""

import shutil

import pytest

SMALL = (360, 288)


@pytest.fixture(scope="session")
def clips(tmp_path_factory):
    """Factory for cached generated clips: ``clips("flash", offset_ms=120)``."""
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg and ffprobe are needed to generate test clips")
    pytest.importorskip("numpy")
    from capture.calibration import synthetic

    folder = tmp_path_factory.mktemp("calibration-clips")
    made = {}

    def make(kind, **settings):
        key = (kind, tuple(sorted(settings.items())))
        if key not in made:
            path = folder / f"{kind}-{len(made)}.mkv"
            if kind == "flash":
                made[key] = synthetic.flash_click_clip(path, **{"size": SMALL, **settings})
            elif kind == "sections":
                made[key] = synthetic.blank_sections_clip(path, list(settings["sections"]), size=SMALL)
            else:
                made[key] = synthetic.interlaced_clip(path, kind, **{"size": SMALL, **settings})
        return made[key]

    return make
