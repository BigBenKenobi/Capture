"""The window wires the Library to the Edit tab and announces finished work."""

import json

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
    win = main_window.MainWindow(settings)
    win.show()
    qapp.processEvents()
    yield win
    win.record.shutdown()
    win.convert.shutdown()
    win.edit.shutdown()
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
