"""A real (generated-signal) capture stores recording state and integrity separately."""

import json
import os
import shutil
import signal
import subprocess
import sys
import time

import pytest

from capture.metadata.session import load_session
from capture.metadata.states import IntegrityState, RecordingState

pytestmark = [
    pytest.mark.ffmpeg,
    pytest.mark.skipif(
        os.name != "posix" or not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe", "stdbuf")),
        reason="Linux FFmpeg tools required",
    ),
]

RECORD = [sys.executable, "-B", "-m", "capture", "record", "--synthetic", "--headless", "--stall-after", "0"]


def test_completed_capture_is_complete_and_passed(tmp_path):
    session = tmp_path / "complete"
    run = subprocess.run(
        [*RECORD, "--duration", "5", "--output", str(session)], capture_output=True, text=True, timeout=60
    )
    assert run.returncode == 0, run.stdout + run.stderr
    record = load_session(session)
    assert record.state_stored
    assert (record.state.recording, record.state.integrity) == (RecordingState.COMPLETE, IntegrityState.PASSED)
    assert [entry["to"] for entry in record.state.history] == ["complete", "checking", "passed"]
    assert record.problems == []
    stored = json.loads((session / "session.json").read_text())
    assert stored["schema_version"] == 1
    assert stored["hardware_verified"] is False
    assert json.loads((session / "report.json").read_text())["schema_version"] == 1


def test_early_stop_passes_integrity_but_stays_stopped_early(tmp_path):
    session = tmp_path / "early"
    command = [*RECORD, "--duration", "60", "--output", str(session)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        try:
            deadline = time.monotonic() + 15
            while not (session / "master.mkv").exists():
                assert process.poll() is None and time.monotonic() < deadline, "Capture did not start"
                time.sleep(0.05)
            time.sleep(4)
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=40)
        finally:
            if process.poll() is None:
                process.kill()
    report = json.loads((session / "report.json").read_text())
    assert report["automatic_checks"] == "incomplete", stdout + stderr
    assert report["errors"] == []
    assert process.returncode == 1  # the command line still reports an unfinished duration
    state = load_session(session).state
    assert state.recording is RecordingState.STOPPED_EARLY
    assert state.integrity is IntegrityState.PASSED
    assert not state.was_interrupted
