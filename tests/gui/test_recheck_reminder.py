"""The Library's reminder to check stored recordings again, driven offscreen."""

import json
import time
from datetime import UTC, datetime, timedelta

import pytest
from PySide6.QtCore import QObject, Signal

from capture import archive
from capture.archive import history
from capture.notifications import CallbackBackend, Event
from capture.recording import lifecycle
from capture.ui import app_settings
from capture.ui.main_window import LibraryTab


class FakeRecordTab(QObject):
    recorded = Signal(str, bool)

    def __init__(self, root, settings):
        super().__init__()
        self.root, self.settings = root, settings
        self.output = None
        self.recording = False

    def busy(self):
        return self.recording


def make_recording(root, name, checksummed_days_ago):
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "master.mkv").write_bytes(b"\x07" * 200_000)
    (folder / "source.framehash").write_text("hashes\n")
    document = lifecycle.new_session_document({"arguments": {}, "command": [], "synthetic": True})
    (folder / "session.json").write_text(json.dumps(document))
    report = {"errors": [], "clean_exit": True, "automatic_checks": "pass", "capture_seconds": 5, "stalls": []}
    lifecycle.recording_finished(folder, report, 5)
    lifecycle.checking_finished(folder, report)
    archive.generate_manifest(folder)
    path = folder / history.HISTORY_PATH
    data = json.loads(path.read_text())
    data["events"][-1]["at"] = (datetime.now(UTC) - timedelta(days=checksummed_days_ago)).isoformat(timespec="seconds")
    path.write_text(json.dumps(data))
    return folder


@pytest.fixture
def library(qapp, settings, tmp_path):
    root = tmp_path / "captures"
    for name, days in (("Tape-001", 400), ("Tape-002", 250), ("Tape-003", 2)):
        make_recording(root, name, days)
    tab = LibraryTab(FakeRecordTab(root, settings))
    tab.root = root
    yield tab
    tab.archive.shutdown()


def finish(qapp, tab):
    deadline = time.monotonic() + 20
    while tab.archive.running():
        assert time.monotonic() < deadline, "the archive job did not finish"
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    return tab.archive.status.text()


def test_the_row_names_the_recordings_that_are_due(library):
    assert library.recheck.isHidden()  # nothing is shown until the first look
    due = library.recheck.look()
    assert [item.path.name for item in due] == ["Tape-001", "Tape-002"]
    assert not library.recheck.isHidden()
    text = library.recheck.text.text()
    assert "2 recordings" in text and "Tape-001, Tape-002" in text and "Tape-003" not in text
    assert library.recheck.check.text() == "Check them now"


def test_check_them_now_checks_every_due_recording_and_clears_the_row(qapp, library):
    library.recheck.look()
    library.recheck.check.click()
    assert "all 2 recordings" in finish(qapp, library)
    for name in ("Tape-001", "Tape-002"):
        assert archive.last_verification(library.root / name)["result"] == "passed"
    assert archive.last_verification(library.root / "Tape-003") is None
    assert library.recheck.due == [] and library.recheck.isHidden()


def test_a_damaged_recording_is_reported_and_the_others_are_still_checked(qapp, library):
    master = library.root / "Tape-001" / "master.mkv"
    data = bytearray(master.read_bytes())
    data[9] ^= 0xFF
    master.write_bytes(data)
    library.recheck.look()
    library.recheck.check.click()
    message = finish(qapp, library)
    assert "1 of 2 recordings have a problem" in message and "Tape-001: master.mkv (master) is modified" in message
    assert archive.last_verification(library.root / "Tape-002")["result"] == "passed"
    assert library.recheck.isHidden()  # the failed one now shows as failed, not as a reminder


def test_not_now_hides_the_row_until_something_new_is_due(library):
    library.recheck.look()
    library.recheck.later.click()
    assert library.recheck.isHidden()
    library.recheck.look()
    assert library.recheck.isHidden() and len(library.recheck.due) == 2


def test_nothing_is_read_or_started_while_recording(library):
    library.record.recording = True
    assert library.recheck.look() == [] and library.recheck.isHidden()
    library.record.recording = False
    library.recheck.look()
    library.record.recording = True
    library.recheck.check.click()
    assert not library.archive.running() and "recording is in progress" in library.archive.status.text()
    assert not library.recheck.isHidden()


def test_one_due_recording_is_named_alone(library):
    library.recheck.set_days(300)
    text = library.recheck.text.text()
    assert text.startswith("Time to check Tape-001 again") and "since it was recorded" in text
    assert library.recheck.check.text() == "Check it now"
    library.recheck.set_days(0)
    assert library.recheck.isHidden() and library.recheck.due == []


def test_the_window_follows_the_setting_and_notifies_at_most_once_a_week(make_window, tmp_path):
    root = tmp_path / "captures"
    make_recording(root, "Tape-001", 400)
    window = make_window()
    seen = []
    window.notifier.add_backend(CallbackBackend(seen.append))
    window.library.refresh()
    assert window.library.recheck.days == 180

    window.library.recheck.look()
    assert [n.event for n in seen] == [Event.RECHECK_DUE] and "Tape-001" in seen[0].body
    assert window.store.get("verification.recheck_reminded_at")
    window.library.recheck.look()
    assert len(seen) == 1  # the row stays; the desktop notification does not repeat

    window.store.set("verification.recheck_reminded_at", (datetime.now(UTC) - timedelta(days=8)).isoformat())
    window.library.recheck.look()
    assert len(seen) == 2

    window.store.set("verification.recheck_days", 0)
    app_settings.apply_all(window)
    assert window.library.recheck.isHidden() and window.library.recheck.due == []
