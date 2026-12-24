"""The window wires the Library to the Edit tab and announces finished work."""

import hashlib
import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from capture.notifications import CallbackBackend, Event
from capture.ui import main_window


@pytest.fixture
def window(qapp, settings, tmp_path, monkeypatch):
    monkeypatch.setenv("CAPTURE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(main_window, "find_devices", lambda: (None, None))
    root = tmp_path / "captures" / "Tape-001"
    root.mkdir(parents=True)
    (root / "master.mkv").write_bytes(b"\x00" * 1024)
    (root / "tape.json").write_text(json.dumps({"tape": "Wedding"}))
    report = {
        "errors": [],
        "clean_exit": True,
        "stop": {"reason": "duration reached"},
        "capture_seconds": 90,
        "automatic_checks": "pass",
        "master": {"video": {}, "audio": {}},
    }
    (root / "report.json").write_text(json.dumps(report))  # a recording that finished normally
    win = main_window.MainWindow(settings)
    win.show()
    qapp.processEvents()
    yield win
    win.record.shutdown()
    win.convert.shutdown()
    win.edit.shutdown()
    win.queue.shutdown()
    win.library.shutdown()
    win.deleteLater()


def test_library_opens_a_recording_in_the_edit_tab(window, qapp, tmp_path):
    assert window.notifier.backends == [], "no real desktop notifications from an offscreen session"
    window.library.refresh()
    window.library.list.setCurrentRow(0)
    window.library.request_edit()
    assert window.tabs.currentWidget() is window.edit
    assert window.edit.session == tmp_path / "captures" / "Tape-001"
    assert window.edit.sessions.currentText() == "Tape-001"


def test_finished_recordings_and_exports_are_announced(window, tmp_path):
    seen = []
    window.notifier.add_backend(CallbackBackend(seen.append))
    folder = str(tmp_path / "captures" / "Tape-001")
    window.record.recorded.emit(folder, True)
    window.record.recorded.emit(folder, False)
    assert [n.event for n in seen] == [
        Event.RECORDING_COMPLETED,
        Event.VERIFICATION_COMPLETED,
        Event.RECORDING_COMPLETED,
        Event.VERIFICATION_FAILED,
    ]
    assert all("Tape-001" in n.title + n.body for n in seen)


def test_the_finish_is_announced_at_the_save_and_the_check_result_later(window, tmp_path):
    seen = []
    window.notifier.add_backend(CallbackBackend(seen.append))
    folder = str(tmp_path / "captures" / "Tape-001")
    window.record.saved.emit(folder)
    assert [n.event for n in seen] == [Event.RECORDING_COMPLETED], "said when the tape stops, not after the check"
    window.record.recorded.emit(folder, True)
    assert [n.event for n in seen] == [Event.RECORDING_COMPLETED, Event.VERIFICATION_COMPLETED]


def test_a_recording_that_never_started_is_announced_as_a_problem(window, tmp_path):
    seen = []
    window.notifier.add_backend(CallbackBackend(seen.append))
    folder = tmp_path / "captures" / "Tape-001"
    (folder / "master.mkv").unlink()
    window.record.recorded.emit(str(folder), False)
    assert [n.event for n in seen] == [Event.RECORDING_INTERRUPTED]
    assert "did not start" in seen[0].body


def test_trouble_during_a_recording_is_announced_once(window, tmp_path):
    from types import SimpleNamespace

    seen = []
    window.notifier.add_backend(CallbackBackend(seen.append))
    window.record.output = tmp_path / "captures" / "Tape-001"
    window.record.bridge.phase.emit("recording")
    lost = {"kind": "signal_loss", "severity": "severe", "message": "Picture and sound both look lost."}
    for events, disk in (([], None), ([lost], None), ([lost], "warning"), ([lost], "warning")):
        window.record.bridge.health.emit(
            SimpleNamespace(disk_level=disk, active_signal_events=events, device_connected=True)
        )
    assert [n.event for n in seen] == [Event.SIGNAL_LOSS, Event.LOW_DISK_SPACE]
    assert all("Tape-001" in n.body and n.critical for n in seen)


def test_an_interrupted_recording_is_announced_as_interrupted(window, tmp_path):
    seen = []
    window.notifier.add_backend(CallbackBackend(seen.append))
    folder = tmp_path / "captures" / "Tape-001"
    (folder / "report.json").unlink()  # the recorder never got to write its report
    window.record.output = folder  # the recording that just ended; another recording's reason is never borrowed
    window.record.last_report = {"reliability": {"failure_causes": [{"message": "The capture device was unplugged."}]}}
    window.record.recorded.emit(str(folder), True)
    assert [n.event for n in seen] == [Event.RECORDING_INTERRUPTED, Event.VERIFICATION_COMPLETED]
    assert "unplugged" in seen[0].body


def test_batch_results_from_the_queue_are_announced(window):
    seen = []
    window.notifier.add_backend(CallbackBackend(seen.append))
    assert window.queue.converter is window.convert
    window.queue.batch_finished.emit("backup", 3, 0)
    window.queue.batch_finished.emit("backup", 2, 1)
    window.queue.batch_finished.emit("conversion", 2, 0)
    assert [n.event for n in seen] == [Event.BACKUP_COMPLETED, Event.BACKUP_FAILED, Event.CONVERSION_COMPLETED]
    assert "3 tapes" in seen[0].body and "1 not backed up" in seen[1].body and seen[1].critical


def test_new_notification_preferences_take_effect(window):
    seen = []
    window.notifier.add_backend(CallbackBackend(seen.append))
    window.apply_notification_settings({"events": {"backup_completed": False}})
    window.queue.batch_finished.emit("backup", 1, 0)
    assert seen == []


def test_the_queue_shows_why_the_real_convert_tab_refused_a_copy(window, qapp, tmp_path):
    """This recording has no measured field order, so the Convert tab will not guess one."""
    folder = tmp_path / "captures" / "Tape-001"
    batch = window.queue.session()
    item = batch.add("Wedding")
    batch.mark_started(item, folder)
    batch.mark_recorded(item, 60.0, False, folder)
    window.queue.start_copies()
    assert window.queue.converter_jobs(window.convert) == []
    assert batch.items[0].conversion == "failed"
    assert "field order" in window.queue.list.item(0).text()
    assert not window.queue.copy_timer.isActive()


@pytest.mark.ffmpeg
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is needed")
def test_the_queue_follows_a_viewing_copy_made_by_the_real_convert_tab(window, qapp, tmp_path):
    """A short real master with a measured field order: the copy is accepted, made and marked done."""
    folder = tmp_path / "captures" / "Tape-001"
    master = folder / "master.mkv"
    master.unlink()
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=size=720x576:rate=25:duration=1"]
        + ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1", "-ac", "2"]
        + ["-vf", "setfield=tff", "-flags", "+ildct+ilme", "-c:v", "ffv1", "-level", "3", "-pix_fmt", "yuv422p"]
        + ["-c:a", "pcm_s16le", str(master)],
        check=True,
    )
    report = json.loads((folder / "report.json").read_text())
    report["master"]["field_order"] = {"idet_counts": {"tff": 25, "bff": 0}}
    (folder / "report.json").write_text(json.dumps(report))
    before = (hashlib.sha256(master.read_bytes()).hexdigest(), master.stat().st_mtime_ns)
    # Lossless FFV1 + PCM, which every FFmpeg build can encode.
    window.convert.profile.setCurrentIndex(window.convert.profile.findData("restored-hq"))
    batch = window.queue.session()
    item = batch.add("Wedding")
    batch.mark_started(item, folder)
    batch.mark_recorded(item, 1.0, False, folder)
    finished = []
    window.queue.batch_finished.connect(lambda *values: finished.append(values))

    window.queue.start_copies()
    assert batch.items[0].conversion == "running", window.queue.list.item(0).text()
    limit = time.monotonic() + 120
    while batch.items[0].conversion == "running":
        assert time.monotonic() < limit, "the viewing copy did not finish"
        qapp.processEvents()
        time.sleep(0.05)
    assert batch.items[0].conversion == "done", window.queue.list.item(0).text()
    assert finished == [("conversion", 1, 0)]
    job = window.queue.converter_jobs(window.convert)[-1]
    assert Path(job.output).is_file() and Path(job.output) != master
    assert (hashlib.sha256(master.read_bytes()).hexdigest(), master.stat().st_mtime_ns) == before
