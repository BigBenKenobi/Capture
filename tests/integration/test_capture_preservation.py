"""A real (generated-signal) capture leaves provenance and archival checksums behind."""

import os
import shutil
import subprocess
import sys

import pytest

from capture import archive, provenance
from capture.metadata.session import load_session
from capture.metadata.states import ArchiveState, IntegrityState

pytestmark = [
    pytest.mark.ffmpeg,
    pytest.mark.skipif(
        os.name != "posix" or not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe", "stdbuf")),
        reason="Linux FFmpeg tools required",
    ),
]

RECORD = [sys.executable, "-B", "-m", "capture", "record", "--synthetic", "--headless", "--stall-after", "0"]


def test_capture_records_provenance_checksums_and_backs_up(tmp_path):
    session = tmp_path / "library" / "tape"
    session.parent.mkdir()
    run = subprocess.run(
        [*RECORD, "--duration", "5", "--output", str(session)], capture_output=True, text=True, timeout=60
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "Could not" not in run.stderr

    record = provenance.read_provenance(session)
    assert record["origin"] == "recorded"
    assert record["ffmpeg"]["version"] and record["ffmpeg"]["configuration"]
    assert record["operating_system"]["kernel"]
    assert record["capture_device"]["synthetic"] is True
    assert record["settings"]["video_codec"] == "ffv1"
    assert record["settings"]["pixel_format"]["master"] == "yuv422p"
    assert record["settings"]["audio_sample_rate"]["master"] == 48000
    assert record["command"][0] == "ffmpeg"
    assert record["started_at"] < record["ended_at"]
    assert record["verification"]["automatic_checks"] == "pass"

    manifest = archive.read_manifest(session)
    assert {"master.mkv", "source.framehash", "packets.jsonl", "audio-clock.txt", "capture.log"} <= set(manifest)
    assert archive.verify_session(session).passed
    state = load_session(session).state
    assert (state.integrity, state.archive) == (IntegrityState.PASSED, ArchiveState.LOCAL_ONLY)

    drive = tmp_path / "drive"
    drive.mkdir()
    backup = subprocess.run(
        [sys.executable, "-B", "-m", "capture.archive", "backup", str(session), "--to", str(drive)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert backup.returncode == 0, backup.stdout + backup.stderr
    assert (drive / "tape" / "master.mkv").read_bytes() == (session / "master.mkv").read_bytes()
    assert load_session(session).state.archive is ArchiveState.VERIFIED
    # The capture audit's own verdict is unchanged by any of this.
    assert load_session(session).state.integrity is IntegrityState.PASSED
