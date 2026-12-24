"""The Record tab shows live capture health and offers to recover interrupted recordings."""

import os
import shutil
import sys
from pathlib import Path

import pytest
from PySide6.QtWidgets import QMessageBox

from capture.metadata.session import load_session
from capture.metadata.states import RecordingState
from capture.reliability.health import HealthTracker
from capture.reliability.signal_events import SignalMonitor
from capture.ui.main_window import RecordTab

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "reliability"))
import faults  # noqa: E402


@pytest.fixture
def tab(qapp, settings, tmp_path):
    (tmp_path / "captures").mkdir()
    record = RecordTab(settings)
    yield record
    record.shutdown()
    record.deleteLater()


def test_health_numbers_and_warnings_are_shown_while_recording(qapp, tab):
    tracker, monitor = HealthTracker(), SignalMonitor()
    for frame in range(250):
        if frame not in (100, 101):
            tracker.packet(0, frame / 25, 1 / 25, 20000, observed_at=frame / 25)
    for step in range(1, 12):
        monitor.master_progress(step * 0.5 + 10, 9.96, 9.96)  # nothing new reaches the disk
    tab.state = "recording"
    tab.show_health(tracker.snapshot(15.5, signal=monitor, device_connected=False))
    assert tab.stats["frames"].text() == "248"
    assert ">2<" in tab.stats["missing"].text()
    assert "25.00" in tab.stats["fps"].text()
    assert "Disconnected" in tab.stats["device"].text()
    assert not tab.alerts.isHidden()
    assert "Nothing was being written" in tab.alerts.text()


def test_health_is_ignored_when_not_recording(qapp, tab):
    before = tab.stats["frames"].text()
    tab.show_health(HealthTracker().snapshot(1.0))
    assert tab.stats["frames"].text() == before
    assert tab.alerts.isHidden()


def test_no_button_when_nothing_was_interrupted(qapp, tab):
    tab.find_interrupted()
    assert tab.recover_button.isHidden()


@pytest.mark.ffmpeg
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
def test_interrupted_recording_is_offered_and_recovered_without_touching_the_master(wait_until, tab):
    session = faults.old(faults.ffmpeg_crash(tab.root / "wedding-1994"))
    before = faults.sha256(session / "master.mkv")
    tab.find_interrupted()
    assert not tab.recover_button.isHidden()
    assert "Recover 1 interrupted recording" in tab.recover_button.text()
    tab.recover_button.click()
    wait_until(lambda: "recovered into" in tab.result.text(), 60, "recovery to finish")
    assert "matches what was captured" in tab.result.text()
    assert "incomplete" in tab.result.text()
    assert (session / "recovery" / "attempt-001" / "recovered.mkv").is_file()
    assert faults.sha256(session / "master.mkv") == before
    assert load_session(session).state.recording is RecordingState.RECOVERED
    assert tab.recover_button.isHidden()  # nothing left to recover


# ---- through the real recorder, on the built-in test signal (needs the engine's FFmpeg features)

from collections import namedtuple  # noqa: E402

from test_recording import needs_engine, start_recording, wait_for_result  # noqa: E402

from capture.recording.guard import DISK_STOP_REASON  # noqa: E402
from capture.recovery import marker_status  # noqa: E402


@needs_engine
@pytest.mark.ffmpeg
def test_live_health_is_shown_and_the_session_is_marked_while_recording(make_window, wait_until):
    record = start_recording(make_window("synthetic"), wait_until)
    wait_until(lambda: record.stats["fps"].text().endswith("fps"), 30, "live health numbers")
    assert marker_status(record.output)[0] == "live"
    wait_until(lambda: int(record.stats["frames"].text().replace(",", "") or 0) > 50, 30, "frames to be counted")
    assert ">0<" in record.stats["missing"].text()
    record.button.click()
    wait_for_result(record, wait_until)
    assert marker_status(record.output)[0] == "absent"
    reliability = record.last_report["reliability"]
    assert reliability["internal_errors"] == 0
    assert reliability["health"]["missing_frames"] == 0
    assert load_session(record.output).state.recording is RecordingState.COMPLETE
    assert record.recover_button.isHidden()


@needs_engine
@pytest.mark.ffmpeg
def test_low_disk_space_stops_the_recording_safely_and_says_why(make_window, wait_until):
    record = start_recording(make_window("synthetic"), wait_until)
    wait_until(lambda: record.stats["fps"].text().endswith("fps"), 30, "live health numbers")
    usage = namedtuple("usage", "total used free")
    record.recorder.guard.disk._usage = lambda _path: usage(0, 0, 64 * 1024**2)  # the disk is suddenly almost full
    wait_for_result(record, wait_until)
    report = record.last_report
    assert report["stop"]["reason"] == DISK_STOP_REASON
    assert report["clean_exit"]
    assert "disk was almost full" in record.result.text()
    state = load_session(record.output).state
    assert state.recording is RecordingState.INTERRUPTED  # not the operator's choice, and it stays on record
    assert (record.output / "master.mkv").stat().st_size > 0

    # The rest of the tape goes into a new, linked part; the interrupted one is left as it is.
    first = record.output
    master_before = faults.sha256(first / "master.mkv")
    assert not record.continue_button.isHidden()
    record.continue_button.click()
    wait_until(lambda: record.state == "recording", 20, "the next part to start")
    assert record.output.name == f"{first.name} part 2"
    wait_until(lambda: (record.output / "master.mkv").exists(), 20, "the next part's master")
    wait_until(lambda: record.stats["elapsed"].text() >= "0:00:03", 20, "three seconds of the next part")
    record.button.click()
    wait_for_result(record, wait_until)
    assert "Saved and checked" in record.result.text(), record.result.text()
    assert load_session(record.output).state.recording is not RecordingState.INTERRUPTED
    assert (record.output / "part.json").is_file() and (first / "part.json").is_file()
    assert faults.sha256(first / "master.mkv") == master_before
    assert load_session(first).state.recording is RecordingState.INTERRUPTED


# ---- device picker, device test, screen-on option and continuing an interrupted tape

from capture.reliability import device as device_guard  # noqa: E402
from capture.ui import main_window  # noqa: E402

LIVE2 = device_guard.CaptureDevice(
    "USB Live 2", "/dev/video3", "hw:CARD=Audio,DEV=0", {"stable_id": "usb:2040:c220:0013567890"}, "usb"
)
OTHER = device_guard.CaptureDevice(
    "Other Grabber", "/dev/video0", "hw:CARD=Grabber,DEV=0", {"stable_id": "usb:1b71:3002:port-1-6"}, "usb"
)
WEBCAM = device_guard.CaptureDevice("Laptop Camera", "/dev/video1", None, {"stable_id": "usb:04f2:b6d9:port-1-8"})


@pytest.fixture
def make_tab(qapp, settings, tmp_path, monkeypatch):
    monkeypatch.setenv("CAPTURE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(main_window, "find_devices", lambda: (None, None))
    monkeypatch.setattr(main_window, "IdlePreview", lambda *arguments, **options: None)  # no real device to open
    (tmp_path / "captures").mkdir()
    tabs = []

    def build(devices=()):
        monkeypatch.setattr(main_window, "capture_devices", lambda: list(devices))
        record = RecordTab(settings)
        tabs.append(record)
        qapp.processEvents()
        return record

    yield build
    for record in tabs:
        record.shutdown()
        record.deleteLater()


def test_the_usb_live2_is_preferred_and_a_camera_without_sound_is_not_picked(make_tab):
    record = make_tab([WEBCAM, OTHER, LIVE2])
    assert (record.video, record.audio) == ("/dev/video3", "hw:CARD=Audio,DEV=0")
    assert not record.device.isHidden()  # more than one device: the choice is shown
    assert record.device.currentText() == "USB Live 2"
    assert "no sound found" in record.device.itemText(0)


def test_choosing_another_device_is_remembered_by_hardware_identity(make_tab, settings):
    record = make_tab([LIVE2, OTHER])
    record.device.setCurrentIndex(1)
    record.device_chosen(1)
    assert (record.video, record.audio) == ("/dev/video0", "hw:CARD=Grabber,DEV=0")
    assert settings.value("device_id") == "usb:1b71:3002:port-1-6"
    again = make_tab([OTHER, LIVE2])  # next start, listed in another order
    assert again.video == "/dev/video0" and again.device.currentText() == "Other Grabber"


def test_single_device_needs_no_picker_and_no_device_explains_itself(make_tab):
    record = make_tab([OTHER])
    assert record.video == "/dev/video0" and record.device.isHidden() and not record.test_device.isHidden()
    nothing = make_tab([])
    assert (nothing.video, nothing.audio) == (None, None)
    nothing.tape.setText("Holiday")
    nothing.button.click()
    assert "No capture device" in nothing.result.text()


def test_device_test_reports_what_arrived_and_gives_the_window_back(make_tab, wait_until, monkeypatch):
    record = make_tab([LIVE2])
    asked = []

    def working(target, channel=0, **options):
        asked.append((target.video, target.audio, channel))
        return {"ok": True, "frames": 75, "problems": [], "log_tail": ""}

    monkeypatch.setattr(device_guard, "check_device", working)
    record.test_device.click()
    assert not record.button.isEnabled()  # no recording can start in the middle of the test
    wait_until(lambda: "device is working" in record.result.text(), 10, "the test result")
    assert asked == [("/dev/video3", "hw:CARD=Audio,DEV=0", record.input.currentData())]
    assert "Nothing was recorded" in record.result.text()
    assert record.button.isEnabled() and record.test_device.isEnabled()

    monkeypatch.setattr(
        device_guard,
        "check_device",
        lambda *a, **k: {"ok": False, "frames": 0, "problems": ["The device is in use by another program."]},
    )
    record.test_device.click()
    wait_until(lambda: "found a problem" in record.result.text(), 10, "the failed test result")
    assert "in use by another program" in record.result.text()
    assert record.button.isEnabled()


def test_screen_on_option_is_remembered(make_tab, settings):
    record = make_tab([LIVE2])
    assert not record.display_awake.isChecked()  # the default leaves screen blanking alone
    record.display_awake.setChecked(True)
    assert settings.value("display_awake") == "true"
    assert make_tab([LIVE2]).display_awake.isChecked()


@pytest.mark.ffmpeg
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
def test_interrupted_tape_can_be_continued_as_a_linked_part_without_touching_the_first(make_tab, monkeypatch):
    import json

    started = []
    monkeypatch.setattr(main_window, "Recorder", lambda args, bridge: started.append(args) or object())
    record = make_tab([LIVE2])
    first = faults.old(faults.ffmpeg_crash(record.root / "wedding-1994"))
    before = faults.sha256(first / "master.mkv")
    record.tape.setText("Wedding 1994")
    record.output = first
    record.tape_info = {"tape": "Wedding 1994"}
    record.show_outcome(first, {"errors": []})
    assert not record.continue_button.isHidden()

    record.continue_button.click()
    assert len(started) == 1
    args = started[0]
    assert args.output.name == "wedding-1994 part 2" and args.continues == "wedding-1994"
    assert args.display_awake is False
    part = json.loads((args.output / "part.json").read_text())
    assert (part["part"], part["continues"], part["tape_session"]) == (2, "wedding-1994", "wedding-1994")
    assert json.loads((first / "part.json").read_text())["parts"] == ["wedding-1994", "wedding-1994 part 2"]
    assert record.tape_info["continues"] == "wedding-1994"
    assert record.continue_button.isHidden()
    assert faults.sha256(first / "master.mkv") == before
    assert sorted(path.name for path in args.output.iterdir()) == ["part.json"]  # nothing else was made up


@pytest.mark.ffmpeg
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
def test_signal_loss_is_shown_as_its_own_outcome_with_the_times_and_never_as_a_plain_pass(make_tab):
    import json

    from capture.metadata.states import IntegrityState, SignalQualityState
    from capture.recording import lifecycle

    record = make_tab([LIVE2])
    session = faults.complete_session(record.root / "holiday-1992")
    report = json.loads((session / "report.json").read_text())
    report.update(
        automatic_checks="signal_loss",
        master={"video": {"discontinuities": 7}, "audio": {"discontinuities": 0}},
        signal_loss={
            "explained": True,
            "losses": [{"start": 33.0, "end": 48.4}, {"start": 64.8, "end": 77.7}],
            "video_seconds_missing": 0.278,
        },
    )
    (session / "report.json").write_text(json.dumps(report))
    lifecycle.checking_finished(session, report)
    announced = []
    record.recorded.connect(lambda folder, passed: announced.append(passed))
    record.output, record.tape_info = session, {"tape": "Holiday 1992"}
    record.show_outcome(session, report)

    text = record.result.text()
    assert "picture signal was lost" in text and "Saved and checked" not in text
    assert "0:00:33 to 0:00:48" in text and "0:01:04 to 0:01:17" in text
    assert "7 pictures are missing" in text and "sound is complete" in text
    assert not record.copy_details.isHidden()
    state = load_session(session).state
    assert (state.integrity, state.signal_quality) == (IntegrityState.PASSED, SignalQualityState.SEVERE)
    assert (
        state.summary() != f"{state.recording.label}  ·  {state.integrity.label}"
    )  # the list shows the signal problem
    assert json.loads((session / "tape.json").read_text())["checks"] == "signal_loss"
    assert announced == [True]  # the master itself is verified, so later steps may use it


def unplugged(make_tab, device_loss, errors=()):
    """Show the outcome of a checked recording whose capture device was unplugged."""
    import json

    from capture.recording import lifecycle

    record = make_tab([LIVE2])
    session = faults.complete_session(record.root / "holiday-1992")
    report = json.loads((session / "report.json").read_text())
    report.update(
        errors=list(errors),
        clean_exit=False,
        automatic_checks="fail" if errors else "incomplete",
        stop={"reason": "capture finished", "terminated": False, "killed": False},
        master={"video": {"discontinuities": 0}, "audio": {"discontinuities": 0}},
        device_loss=device_loss,
        reliability={
            "failure_causes": [
                {"kind": "device_disconnected", "message": "The capture device stopped responding or was unplugged."}
            ]
        },
    )
    (session / "report.json").write_text(json.dumps(report))
    lifecycle.recording_finished(session, report, 0)
    lifecycle.checking_finished(session, report)
    announced = []
    record.recorded.connect(lambda folder, passed: announced.append(passed))
    record.output, record.tape_info = session, {"tape": "Holiday 1992"}
    record.show_outcome(session, report)
    return record, session, announced


@pytest.mark.ffmpeg
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
def test_unplugged_recording_with_a_sound_master_reads_as_interrupted_not_failed(make_tab):
    import json

    from capture.metadata.states import IntegrityState

    loss = {"explained": True, "set_aside_errors": ["Capture exited unexpectedly with status 0."]}
    record, session, announced = unplugged(make_tab, loss)

    text = record.result.text()
    assert "stopped responding or was unplugged" in text  # why, first
    assert "Recording was interrupted" in text and "What was saved passed its checks" in text
    assert "Checks failed" not in text and "Saved and checked" not in text
    assert not record.continue_button.isHidden()
    state = load_session(session).state
    assert (state.recording, state.integrity) == (RecordingState.INTERRUPTED, IntegrityState.PASSED)
    assert json.loads((session / "tape.json").read_text())["checks"] == "pass"
    assert announced == [True]


@pytest.mark.ffmpeg
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
def test_unplugged_recording_with_a_damaged_master_still_reads_as_failed(make_tab):
    import json

    from capture.metadata.states import IntegrityState

    errors = ["Capture exited unexpectedly with status 0.", "Master video decoded content differs at packet 212."]
    loss = {"explained": False, "why_not": "the check found an error that a lost device does not explain"}
    record, session, announced = unplugged(make_tab, loss, errors)

    text = record.result.text()
    assert "Checks failed" in text and "decoded content differs" in text
    assert "does not explain all of this" in text
    assert "passed its checks" not in text
    assert load_session(session).state.integrity is IntegrityState.FAILED
    assert json.loads((session / "tape.json").read_text())["checks"] == "fail"
    assert announced == [False]


# ---- continuing an interrupted tape after the app was closed and opened again


def interrupted_session(folder, tape="Wedding 1994", cause=True):
    """A finished, interrupted recording as left by an unplugged capture device, with the app since closed."""
    import json

    session = faults.complete_session(folder)
    report = json.loads((session / "report.json").read_text())
    report["errors"] = ["Capture exited unexpectedly with status 0"]
    report["clean_exit"] = False
    if cause:
        report["reliability"] = {
            "failure_causes": [
                {"kind": "device_disconnected", "message": "The capture device stopped responding or was unplugged."}
            ]
        }
    (session / "report.json").write_text(json.dumps(report))
    (session / "tape.json").write_text(json.dumps({"schema_version": 1, "tape": tape, "checks": "fail"}))
    assert load_session(session).state.recording is RecordingState.INTERRUPTED  # derived from the report
    return session


@pytest.mark.ffmpeg
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
def test_after_a_restart_the_interrupted_tape_is_offered_for_continuation_and_linked(make_tab, monkeypatch, tmp_path):
    import json

    first = interrupted_session(tmp_path / "captures" / "wedding-1994")
    before = faults.sha256(first / "master.mkv")
    started = []
    monkeypatch.setattr(main_window, "Recorder", lambda args, bridge: started.append(args) or object())
    record = make_tab([LIVE2])  # the app is opened again
    record.find_interrupted()

    assert record.recover_button.isHidden()  # the file was finished properly: nothing to recover
    assert not record.continue_button.isHidden()
    assert record.continue_button.text() == "Continue “Wedding 1994” as a new part"
    assert "was interrupted" in record.result.text()
    assert "stopped responding or was unplugged" in record.result.text()  # why, in plain words
    assert record.tape.text() == "Wedding 1994"

    record.continue_button.click()
    assert len(started) == 1 and started[0].continues == "wedding-1994"
    assert started[0].output.name == "wedding-1994 part 2"
    assert json.loads((first / "part.json").read_text())["parts"] == ["wedding-1994", "wedding-1994 part 2"]
    assert faults.sha256(first / "master.mkv") == before
    assert record.continue_button.isHidden()


@pytest.mark.ffmpeg
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
def test_continuation_is_only_offered_for_the_newest_recording_and_only_once(make_tab, tmp_path):
    import os

    first = interrupted_session(tmp_path / "captures" / "wedding-1994")
    later = faults.complete_session(tmp_path / "captures" / "holiday-1992")
    stamp = (first / "session.json").stat().st_mtime + 60
    os.utime(later / "session.json", (stamp, stamp))
    record = make_tab([LIVE2])
    record.find_interrupted()
    assert record.continue_button.isHidden()  # a newer, complete tape exists: nothing is pushed at the operator
    assert record.result.text() == ""

    # It can still be chosen by hand (the Library's "Continue tape…" button does this).
    assert record.offer_continuation(later) == "Only a recording that was interrupted can be continued as a new part."
    assert record.offer_continuation(first) is None
    assert not record.continue_button.isHidden()

    from capture.reliability import device

    device.continuation_folder(first, "continued")  # a part 2 exists now
    assert "already has a later part" in record.offer_continuation(first)


@pytest.mark.ffmpeg
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
def test_library_button_takes_an_interrupted_tape_to_the_record_tab(make_window, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QMessageBox

    shown = []
    monkeypatch.setattr(QMessageBox, "information", lambda *arguments: shown.append(arguments[2]))
    complete = faults.complete_session(tmp_path / "captures" / "holiday-1992")
    first = interrupted_session(tmp_path / "captures" / "wedding-1994")
    window = make_window("synthetic")
    window.tabs.setCurrentWidget(window.library)

    monkeypatch.setattr(window.library, "selected", lambda: None)
    window.continue_from_library(window.tabs)
    assert "Select the interrupted recording" in shown[-1]
    monkeypatch.setattr(window.library, "selected", lambda: str(complete))
    window.continue_from_library(window.tabs)
    assert "Only a recording that was interrupted" in shown[-1]
    assert window.tabs.currentWidget() is window.library

    monkeypatch.setattr(window.library, "selected", lambda: str(first))
    window.continue_from_library(window.tabs)
    assert window.tabs.currentWidget() is window.record
    assert not window.record.continue_button.isHidden()
    assert window.record.output == first


def test_the_reason_a_recording_stopped_by_itself_is_said_first_in_plain_words(make_tab):
    record = make_tab([LIVE2])
    report = {
        "errors": ["Capture exited unexpectedly with status 0"],
        "reliability": {
            "failure_causes": [
                {"kind": "device_disconnected", "message": "The capture device stopped responding or was unplugged."}
            ]
        },
    }
    headline = record.interruption_headline(report)
    assert headline.startswith("<b style='color:#ffa726'>⚠ Recording stopped: The capture device stopped responding")
    assert "What was recorded up to then is saved" in headline
    assert record.interruption_headline({"errors": []}) == ""
    assert "stopped responding" not in record.outcome_notes(report)  # said once, not twice


def unchecked_interrupted_session(folder, report=True):
    """A whole master that nothing has checked: unplugged with the check postponed, or Capture killed."""
    import json

    session = interrupted_session(folder)
    if report:
        document = json.loads((session / "report.json").read_text())
        del document["automatic_checks"]
        (session / "report.json").write_text(json.dumps(document))
    else:
        (session / "report.json").unlink()
        old = (session / "master.mkv").stat().st_mtime - 60  # not written moments ago: nothing is recording
        os.utime(session / "master.mkv", (old, old))
    return session


@pytest.mark.ffmpeg
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
@pytest.mark.parametrize("report", [True, False], ids=["unplugged, check postponed", "Capture killed, no report"])
def test_interrupted_recordings_with_a_whole_master_are_checked_as_the_setting_says(
    make_tab, monkeypatch, tmp_path, report
):
    session = unchecked_interrupted_session(tmp_path / "captures" / "wedding-1994", report)
    faults.complete_session(tmp_path / "captures" / "checked-already")
    queued, questions, mode = [], [], ["postpone"]
    monkeypatch.setattr(main_window.RecordTab, "check_mode", lambda self: mode[0])
    record = make_tab([LIVE2])
    monkeypatch.setattr(record.checks, "add", queued.append)
    answer = [QMessageBox.StandardButton.No]
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: questions.append(a[2]) or answer[0])

    record.find_interrupted()
    assert (queued, questions) == ([], [])  # postponed means postponed
    assert not record.recover_button.isVisible()  # nothing to salvage: the file is whole

    mode[0] = "ask"
    record.find_interrupted()
    assert queued == [] and len(questions) == 1 and "wedding-1994" in questions[0]
    record.find_interrupted()
    assert len(questions) == 1  # asked once, not on every look at the folder

    record.asked_to_check.clear()
    answer[0] = QMessageBox.StandardButton.Yes
    record.find_interrupted()
    assert queued == [str(session)]

    queued.clear()
    mode[0] = "automatic"
    record.find_interrupted()
    assert queued == [str(session)]  # only the unchecked one, never the recording already checked
