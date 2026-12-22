"""The first-run test recording, made with the real recorder and a generated signal."""

import shutil
import subprocess

import pytest

from capture.firstrun import checks

pytestmark = [pytest.mark.ffmpeg, pytest.mark.slow]


def recorder_can_run():
    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe", "stdbuf")):
        return False
    help_text = subprocess.run(["ffmpeg", "-hide_banner", "-h", "full"], capture_output=True, text=True).stdout
    return "-readrate_catchup" in help_text


@pytest.mark.skipif(not recorder_can_run(), reason="needs FFmpeg 7.1 or newer (-readrate_catchup) and stdbuf")
def test_generated_signal_test_recording_passes_and_leaves_nothing_behind(tmp_path):
    existing = tmp_path / "tape-001"
    existing.mkdir()
    (existing / "master.mkv").write_bytes(b"an earlier recording")

    result = checks.test_recording(tmp_path, checks.Environment(), seconds=6)

    assert result.status == checks.OK, result.details
    assert result.data == {"hardware": False, "seconds": 6, "automatic_checks": "pass"}
    assert [path.name for path in tmp_path.iterdir()] == ["tape-001"]
    assert (existing / "master.mkv").read_bytes() == b"an earlier recording"
