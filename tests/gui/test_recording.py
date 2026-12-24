"""Record-tab workflows on the built-in test signal: the same recorder as a tape, no hardware.

These run FFmpeg and need the engine's full feature set (``capture check-ffmpeg``), so they
are skipped on machines whose FFmpeg is too old. They prove the window's behaviour, never
the capture hardware.
"""

import json
import shutil
import sys

import pytest
from PySide6.QtWidgets import QMessageBox

from capture.engine import preview_check
from capture.metadata.session import load_session
from capture.metadata.states import IntegrityState, RecordingState
from capture.ui import background_checks


def engine_ready():
    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe", "stdbuf")):
        return False
    try:
        import contextlib
        import io

        with contextlib.redirect_stdout(io.StringIO()):
            preview_check.check_capabilities(analysis=True)
    except (RuntimeError, OSError):
        return False
    return True


needs_engine = pytest.mark.skipif(not engine_ready(), reason="FFmpeg with the required capture features is needed")
pytestmark = [pytest.mark.ffmpeg]


def start_recording(window, wait_until, name="Test tape", seconds=0):
    record = window.record
    record.tape.setText(name)
    if seconds:
        record.stop_seconds = lambda: seconds
    record.button.click()
    assert record.result.text() == ""
    wait_until(lambda: record.state == "recording", 20, "recording to start")
    wait_until(lambda: (record.output / "master.mkv").exists(), 20, "the master file to appear")
    return record


def wait_for_result(record, wait_until, timeout=90):
    """Wait for the file to be finished and for its background check to reach an end."""
    wait_until(lambda: record.state == "idle" and record.recorder is None, timeout, "the recording to finish")
    wait_until(lambda: not record.checks.unfinished(), timeout, "the background check to finish")
    wait_until(lambda: "being checked" not in record.result.text(), 10, "the check result to be shown")


def test_test_signal_can_be_selected_and_shows_it_is_not_a_tape(make_window, wait_until, settings):
    window = make_window()
    record = window.record
    assert record.source.currentData() == "usb-live2"
    assert record.device_label.text() == "USB-Live2 not found"
    record.source.setCurrentIndex(record.source.findData("synthetic"))
    assert record.synthetic
    assert record.device_label.text() == "Test signal · PAL 576i"
    assert "not a tape" in record.signal_light.text()
    assert not record.input.isEnabled()  # composite / S-Video does not apply
    assert settings.value("source") == "synthetic"  # remembered for the next start
    if shutil.which("ffmpeg"):
        frames = []
        record.bridge.frame.connect(frames.append)
        wait_until(lambda: len(frames) >= 3, 20, "live preview frames from the test signal")
        assert len(frames[0]) == preview_check.RGB_BYTES


def test_recording_needs_a_tape_name(make_window):
    record = make_window("synthetic").record
    record.tape.setText("   ")
    record.button.click()
    assert "Give the tape a name" in record.result.text()
    assert record.state == "idle" and record.recorder is None


def test_recording_without_a_device_explains_what_to_do(make_window, tmp_path):
    record = make_window().record
    record.tape.setText("Holiday 1992")
    record.button.click()
    assert "No capture device" in record.result.text()
    assert record.state == "idle" and record.recorder is None
    assert not (tmp_path / "captures").exists()  # nothing was created


def test_unusable_recordings_folder_is_explained(make_window, tmp_path):
    record = make_window("synthetic").record
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    record.root = blocker / "captures"
    record.tape.setText("Holiday 1992")
    record.button.click()
    assert "Cannot" in record.result.text()
    assert record.state == "idle" and record.recorder is None


def test_missing_ffmpeg_is_reported_in_plain_language(make_window, wait_until, monkeypatch, tmp_path):
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    window = make_window("synthetic")
    record = window.record
    wait_until(lambda: "Preview stopped" in record.signal_light.text(), 10, "the preview failure to be shown")
    record.tape.setText("No ffmpeg")
    record.button.click()
    wait_for_result(record, wait_until, 20)
    assert "Checks failed" in record.result.text()
    assert "Install FFmpeg" in record.result.text()
    assert not record.copy_details.isHidden()
    assert window.crash_dialog is None  # an expected problem, not a crash


@needs_engine
def test_start_then_stop_saves_a_verified_master(make_window, wait_until):
    window = make_window("synthetic")
    recorded = []
    window.record.recorded.connect(lambda folder, passed: recorded.append((folder, passed)))
    record = start_recording(window, wait_until, "Wedding 1994")
    assert record.button.text() == "■  Stop"
    assert not record.tape.isEnabled() and not record.source.isEnabled()
    assert window.record.busy()
    wait_until(lambda: record.stats["elapsed"].text() not in ("", "0:00:00", "0:00:01"), 20, "the elapsed timer")
    wait_until(lambda: record.stats["size"].text() not in ("", "—"), 20, "the master size to be shown")
    record.button.click()  # Stop
    assert record.state == "stopping" and not record.button.isEnabled()
    wait_until(lambda: record.state == "idle" and record.recorder is None, 60, "the file to be finished")
    # The check runs after the stop, as a background job: the window is free for the next tape.
    assert "being checked in the background" in record.result.text(), record.result.text()
    assert record.button.isEnabled() and record.button.text().endswith("Record")
    assert recorded == []  # not announced as checked before it is
    assert window.library.list.count() == 1  # but already listed
    wait_for_result(record, wait_until)

    history = [entry["to"] for entry in load_session(record.output).state.history]
    assert history[-2:] == ["checking", "passed"]  # post-capture verification ran after the stop
    assert record.checks_label.isHidden()
    assert "Saved and checked" in record.result.text(), record.result.text()
    assert "Test signal, not a tape" in record.result.text()
    session = load_session(record.output)
    assert (session.state.recording, session.state.integrity) == (RecordingState.COMPLETE, IntegrityState.PASSED)
    assert session.report["stop"]["reason"] == "stop button"
    assert session.report["clean_exit"] is True
    assert session.session["synthetic"] is True and session.session["hardware_verified"] is False
    tape = json.loads((record.output / "tape.json").read_text())
    assert tape["tape"] == "Wedding 1994" and tape["checks"] == "pass" and tape["synthetic"] is True
    assert recorded == [(str(record.output), True)]
    assert record.output.name.startswith("wedding-1994-")
    # The Library discovers the new session with both answers.
    assert window.library.list.count() == 1
    assert "Wedding 1994" in window.library.list.item(0).text()
    assert "Complete  ·  Checks passed" in window.library.list.item(0).text()
    assert record.button.isEnabled() and record.button.text().endswith("Record")


@needs_engine
def test_recording_timer_stops_the_recording_by_itself(make_window, wait_until):
    window = make_window("synthetic")
    record = start_recording(window, wait_until, "Timed", seconds=4)
    wait_until(lambda: record.stats["remaining"].text() not in ("", "—"), 20, "the time-remaining display")
    wait_for_result(record, wait_until)
    session = load_session(record.output)
    assert session.report["stop"]["reason"] == "duration reached"
    assert session.report["duration_completed"] is True
    assert session.report["capture_seconds"] >= 4
    assert (session.state.recording, session.state.integrity) == (RecordingState.COMPLETE, IntegrityState.PASSED)
    assert "Saved and checked" in record.result.text()
    assert "Stopped before the timer" not in record.result.text()


@needs_engine
def test_stopping_before_the_timer_is_stopped_early_with_its_own_integrity_result(make_window, wait_until):
    window = make_window("synthetic")
    record = start_recording(window, wait_until, "Early", seconds=120)
    wait_until(lambda: record.stats["elapsed"].text() >= "0:00:03", 20, "three seconds of recording")
    record.button.click()
    wait_for_result(record, wait_until)
    session = load_session(record.output)
    assert (session.state.recording, session.state.integrity) == (RecordingState.STOPPED_EARLY, IntegrityState.PASSED)
    assert "Stopped before the timer" in record.result.text()
    assert "Stopped early  ·  Checks passed" in window.library.list.item(0).text()


@needs_engine
def test_closing_the_window_while_recording_is_refused_and_the_recording_continues(
    make_window, wait_until, monkeypatch
):
    shown = []
    monkeypatch.setattr(QMessageBox, "information", lambda *arguments: shown.append(arguments[1:3]))
    window = make_window("synthetic")
    record = start_recording(window, wait_until, "Close test")
    size_before = (record.output / "master.mkv").stat().st_size

    assert window.close() is False
    assert window.isVisible()
    assert shown and shown[0][0] == "Recording in progress"
    assert record.state == "recording"
    wait_until(lambda: (record.output / "master.mkv").stat().st_size > size_before, 20, "the master to keep growing")

    record.button.click()
    wait_for_result(record, wait_until)
    session = load_session(record.output)
    assert session.report["clean_exit"] is True
    assert session.state.integrity is IntegrityState.PASSED
    assert window.close() is True  # once idle, the window closes normally


@needs_engine
def test_failed_checks_are_reported_with_reasons_and_technical_details(make_window, wait_until, monkeypatch):
    # The check is a separate process, so the simulated failure is injected into that process.
    script = (
        "import sys\n"
        "from capture.engine import hardware_capture\n"
        "from capture.verification.__main__ import main\n"
        "def broken_validation(root):\n"
        "    raise RuntimeError('Decoded master differs from the input audit (simulated).')\n"
        "hardware_capture.validate_master = broken_validation\n"
        "sys.exit(main(sys.argv[1:]))\n"
    )
    monkeypatch.setattr(
        background_checks, "verification_command", lambda folder: [sys.executable, "-c", script, str(folder)]
    )
    window = make_window("synthetic")
    recorded = []
    window.record.recorded.connect(lambda folder, passed: recorded.append(passed))
    record = start_recording(window, wait_until, "Broken")
    record.button.click()
    wait_for_result(record, wait_until)
    assert "Checks failed" in record.result.text()
    assert "Decoded master differs" in record.result.text()
    assert not record.copy_details.isHidden()
    assert recorded == [False]
    session = load_session(record.output)
    assert session.state.integrity is IntegrityState.FAILED
    assert session.state.recording is RecordingState.COMPLETE  # the recording itself ended normally
    assert session.has_master  # a failed check never removes the master
    assert "Checks failed" in window.library.list.item(0).text()
    assert "Decoded master differs" in record.technical_details()


@needs_engine
def test_next_tape_can_be_recorded_while_the_last_one_is_being_checked(make_window, wait_until):
    """Load test: a recording with a background check beside it. Both must come out clean."""
    window = make_window("synthetic")
    results = {}
    window.record.recorded.connect(lambda folder, passed: results.update({folder: passed}))
    record = start_recording(window, wait_until, "Tape one", seconds=6)
    wait_until(lambda: record.state == "idle" and record.recorder is None, 60, "tape one to be saved")
    first = record.output
    assert load_session(first).state.integrity is not IntegrityState.PASSED  # not claimed before it is checked

    record = start_recording(window, wait_until, "Tape two", seconds=8)  # straight away
    second = record.output
    assert second != first
    wait_for_result(record, wait_until, 180)
    wait_until(lambda: len(results) == 2, 30, "both results")

    assert results == {str(first): True, str(second): True}
    for folder in (first, second):
        session = load_session(folder)
        assert (session.state.recording, session.state.integrity) == (RecordingState.COMPLETE, IntegrityState.PASSED)
        assert json.loads((folder / "tape.json").read_text())["checks"] == "pass"
    reliability = load_session(second).report["reliability"]
    assert (reliability["health"]["missing_frames"], reliability["proven_events"]) == (0, 0)
    assert "Saved and checked" in record.result.text()  # the result area belongs to the newest tape
    assert window.library.list.count() == 2


@needs_engine
def test_a_recording_whose_recorder_was_lost_is_checked_and_still_called_interrupted(make_window, wait_until):
    """Capture killed while recording: FFmpeg finishes the master by itself and no report is saved.

    The kill itself is not repeated here; its leftovers are (whole master, no report, state never
    moved on from "recording"). The master must be checked and the result must say interrupted.
    """
    import hashlib

    from capture.metadata.session import STATE_KEY
    from capture.metadata.states import SessionState
    from capture.recovery import inspect_session

    window = make_window("synthetic")
    window.store.set("verification.after_recording", "postpone")
    record = start_recording(window, wait_until, "Killed tape", seconds=6)
    wait_until(lambda: record.state == "idle" and record.recorder is None, 60, "the recording to be saved")
    folder = record.output
    assert not record.checks.unfinished()  # postponed: nothing has checked it
    (folder / "report.json").unlink()
    document = json.loads((folder / "session.json").read_text())
    document[STATE_KEY] = SessionState().to_dict()
    (folder / "session.json").write_text(json.dumps(document))
    master = hashlib.sha256((folder / "master.mkv").read_bytes()).hexdigest()
    finding = inspect_session(folder, now=(folder / "master.mkv").stat().st_mtime + 60)
    assert (finding.status, finding.needs_recovery, finding.needs_check) == ("interrupted", False, True)

    record.find_interrupted()
    assert not record.checks.unfinished()  # still postponed when the app starts
    window.store.set("verification.after_recording", "automatic")
    wait_until(lambda: inspect_session(folder).status != "active", 30, "the master to count as no longer written")
    record.find_interrupted()
    assert record.checks.unfinished() == [str(folder)]
    wait_until(lambda: not record.checks.unfinished(), 120, "the check to finish")
    wait_until(lambda: "interrupted" in record.result.text(), 10, "the result to be shown")

    session = load_session(folder)
    assert (session.state.recording, session.state.integrity) == (RecordingState.INTERRUPTED, IntegrityState.PASSED)
    assert session.report["reconstructed"] is True
    assert session.report["automatic_checks"] == "incomplete"
    assert session.report["errors"] == []
    text = record.result.text()
    assert "Capture was closed or crashed while it was recording" in text
    assert "Recording was interrupted" in text and "passed its checks" in text
    assert "Saved and checked" not in text
    assert hashlib.sha256((folder / "master.mkv").read_bytes()).hexdigest() == master
    assert inspect_session(folder).needs_check is False


@needs_engine
def test_recording_stays_clean_while_a_conversion_runs_beside_it(make_window, wait_until, tmp_path):
    """Load test: a lossless conversion of another tape runs while the test signal is recorded."""
    import subprocess

    other = tmp_path / "captures" / "older-tape"
    other.mkdir(parents=True)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=size=720x576:rate=25:duration=40"]
        + ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=40", "-ac", "2"]
        + ["-c:v", "ffv1", "-level", "3", "-pix_fmt", "yuv422p", "-c:a", "pcm_s16le", str(other / "master.mkv")],
        check=True,
        timeout=180,
    )
    (other / "tape.json").write_text(json.dumps({"schema_version": 1, "tape": "Older tape"}))
    window = make_window("synthetic")
    convert = window.convert
    for _ in range(2):  # the profile and field order are applied again once the source is known
        convert.profile.setCurrentIndex(convert.profile.findData("restored-hq"))
        convert.field.setCurrentIndex(convert.field.findData("tff"))
        convert.set_source(other / "master.mkv")
    convert.profile.setCurrentIndex(convert.profile.findData("restored-hq"))
    convert.field.setCurrentIndex(convert.field.findData("tff"))
    convert.add_current()
    assert len(convert.jobs) == 1, convert.queue_status.text()
    convert.start.click()
    wait_until(lambda: convert.jobs[0].state == "running", 60, "the conversion to start")

    record = start_recording(window, wait_until, "Beside a conversion", seconds=8)
    wait_for_result(record, wait_until, 240)
    session = load_session(record.output)
    assert (session.state.recording, session.state.integrity) == (RecordingState.COMPLETE, IntegrityState.PASSED)
    reliability = session.report["reliability"]
    assert (reliability["health"]["missing_frames"], reliability["proven_events"]) == (0, 0)

    # The conversion may have been paused to protect the recording; either way it finishes afterwards.
    wait_until(lambda: convert.jobs[0].state not in ("waiting", "running"), 300, "the conversion to finish")
    assert convert.jobs[0].state == "done", (convert.jobs[0].state, convert.jobs[0].error)


@needs_engine
def test_a_clock_change_or_brief_disk_stall_is_noted_and_recording_carries_on(make_window, wait_until, monkeypatch):
    """A real tape cannot be played again: only a lasting fault may stop it."""
    import time

    from capture.engine import hardware_capture

    seen = {}

    def changed_once(self):
        first = seen.setdefault("first", time.monotonic())
        if time.monotonic() - first > 4 and "fired" not in seen:
            seen["fired"] = True
            return True
        return False

    monkeypatch.setattr(hardware_capture.CaptureClock, "changed", changed_once)
    record = start_recording(make_window("synthetic"), wait_until, seconds=14)
    wait_for_result(record, wait_until, 120)
    report = json.loads((record.output / "report.json").read_text())
    assert report["stop"]["reason"] not in ("clock changed", "master stopped")
    assert report["capture_seconds"] >= 13
    assert [hiccup["kind"] for hiccup in report["hiccups"]] == ["clock_changed"]
    assert "clock was changed" in record.result.text()
    assert load_session(record.output).state.recording is RecordingState.COMPLETE


@needs_engine
def test_a_recording_that_cannot_start_never_says_saved(make_window, wait_until, monkeypatch):
    from capture.engine import hardware_capture

    real = hardware_capture.capture_command

    def broken(args, origin):
        command = real(args, origin)
        command[command.index("-i") + 1] = "nosuchfilter=1[out0]"  # FFmpeg cannot open its input, as with a busy device
        return command

    monkeypatch.setattr(hardware_capture, "capture_command", broken)
    window = make_window("synthetic")
    record = window.record
    outcomes = []
    record.recorded.connect(lambda folder, passed: outcomes.append(passed))
    record.tape.setText("Never started")
    record.button.click()
    wait_until(lambda: record.state == "idle" and record.recorder is None and record.result.text(), 60, "the failure")
    text = record.result.text()
    assert "did not start" in text and "Nothing was saved" in text
    assert "Saved." not in text
    assert not record.continue_button.isVisible()
    assert not record.checks.unfinished()  # nothing to check
    assert outcomes == [False]
    assert not (record.output / "master.mkv").exists()
    assert load_session(record.output).state.integrity is IntegrityState.FAILED
    assert record.offer_continuation(record.output) is not None


@needs_engine
def test_details_saved_while_recording_survive_the_finish(make_window, wait_until):
    record = start_recording(make_window("synthetic"), wait_until, seconds=6)
    tape_file = record.output / "tape.json"
    wait_until(tape_file.exists, 20, "the tape details file")
    edited = json.loads(tape_file.read_text())
    edited.update(title="Christmas 1994", people=["Nan", "Pop"])
    tape_file.write_text(json.dumps(edited))
    wait_until(lambda: record.state == "idle" and record.recorder is None, 60, "the recording to finish")
    saved = json.loads(tape_file.read_text())  # at the save, before the check ends
    assert saved["title"] == "Christmas 1994" and saved["people"] == ["Nan", "Pop"]
    assert saved["checks"] == "pending" or saved["checks"] in ("pass", "passed")
    wait_for_result(record, wait_until)
    final = json.loads(tape_file.read_text())
    assert final["title"] == "Christmas 1994" and final["people"] == ["Nan", "Pop"] and final["tape"] == "Test tape"
