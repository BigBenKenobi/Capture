"""Backing up and converting a whole stack of recorded tapes from the Queue tab."""

import hashlib
import json
import time

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QLineEdit

from capture.ui.queue_tab import QueueTab

REPORT = {
    "errors": [],
    "clean_exit": True,
    "stop": {"reason": "duration reached"},
    "capture_seconds": 90,
    "automatic_checks": "pass",
    "master": {"video": {}, "audio": {}},
}


class FakeBridge(QObject):
    phase = Signal(str)


class FakeRecordTab(QObject):
    recorded = Signal(str, bool)

    def __init__(self, root):
        super().__init__()
        self.root = root
        self.output = None
        self.tape = QLineEdit()
        self.bridge = FakeBridge()
        self.recording = False

    def busy(self):
        return self.recording

    def record(self):
        self.output = self.root / f"{self.tape.text().lower()}-2026-12-22_1000"
        self.output.mkdir(parents=True)
        self.recording = True
        self.bridge.phase.emit("recording")
        (self.output / "master.mkv").write_bytes(self.tape.text().encode() * 5000)
        (self.output / "tape.json").write_text(json.dumps({"tape": self.tape.text(), "checks": "pass"}))
        (self.output / "report.json").write_text(json.dumps(REPORT))
        self.recording = False
        self.recorded.emit(str(self.output), True)
        return self.output


class FakeJob:
    def __init__(self, source):
        self.source, self.state = source, "Waiting"


class FakeConvertTab:
    """The parts of the Convert tab the queue relies on: ``queue_recording`` and ``jobs``."""

    def __init__(self):
        self.jobs = []
        self.refuse = set()

    def queue_recording(self, path, start=True):
        if path in self.refuse:
            return None, "This recording's field order is not known yet."
        self.jobs.append(FakeJob(path))
        return self.jobs[-1], ""


@pytest.fixture
def stack(qapp, tmp_path):
    """Three tapes recorded through the queue."""
    record = FakeRecordTab(tmp_path / "captures")
    tab = QueueTab(record)
    tab.names.setText("Alpha, Bravo, Charlie")
    tab.add_names()
    folders = [record.record() for _ in range(3)]
    finished = []
    tab.batch_finished.connect(lambda *values: finished.append(values))
    yield tab, record, folders, finished
    tab.shutdown()
    tab.deleteLater()


def wait(qapp, condition, timeout=20.0):
    limit = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < limit, "timed out"
        qapp.processEvents()
        time.sleep(0.01)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_every_recorded_tape_is_backed_up_and_verified(stack, qapp, tmp_path):
    tab, record, folders, finished = stack
    before = {folder: (digest(folder / "master.mkv"), (folder / "master.mkv").stat().st_mtime_ns) for folder in folders}
    drive = tmp_path / "drive"
    drive.mkdir()
    tab.choose_folder = lambda start: str(drive)
    tab.start_backup()
    assert tab.busy() and not tab.backup_button.isEnabled()
    wait(qapp, lambda: not tab.busy())
    assert [item.backup for item in tab.batch.items] == ["done"] * 3
    for folder in folders:
        copy = drive / folder.name / "master.mkv"
        assert digest(copy) == before[folder][0]
        assert (digest(folder / "master.mkv"), (folder / "master.mkv").stat().st_mtime_ns) == before[folder]
    assert finished == [("backup", 3, 0)]
    assert "3 tapes backed up and verified" in tab.status.text()
    assert all("backup done" in tab.list.item(row).text() for row in range(3))

    tab.start_backup()  # nothing left to do, and no folder is asked for
    assert not tab.busy() and "already backed up" in tab.status.text()


def test_one_tape_that_cannot_be_backed_up_does_not_stop_the_others(stack, qapp, tmp_path):
    tab, record, folders, finished = stack
    (folders[1] / "master.mkv").unlink()
    drive = tmp_path / "drive"
    drive.mkdir()
    tab.choose_folder = lambda start: str(drive)
    tab.start_backup()
    wait(qapp, lambda: not tab.busy())
    assert [item.backup for item in tab.batch.items] == ["done", "failed", "done"]
    assert not (drive / folders[1].name / "master.mkv").exists()
    assert finished == [("backup", 2, 1)]
    assert "master file is missing" in tab.list.item(1).text()

    (folders[1] / "master.mkv").write_bytes(b"restored" * 100)  # running it again retries the failed tape only
    tab.start_backup()
    wait(qapp, lambda: not tab.busy())
    assert [item.backup for item in tab.batch.items] == ["done"] * 3 and finished[-1] == ("backup", 1, 0)


def test_backup_does_not_start_or_continue_while_recording(stack, qapp, tmp_path):
    tab, record, folders, finished = stack
    drive = tmp_path / "drive"
    drive.mkdir()
    asked = []
    tab.choose_folder = lambda start: asked.append(start) or str(drive)
    record.recording = True
    tab.start_backup()
    assert not tab.busy() and not asked and "recording is in progress" in tab.status.text()

    def choose_then_record(start):
        record.recording = True  # a recording starts just as the backup is about to begin
        return str(drive)

    record.recording = False
    tab.choose_folder = choose_then_record
    tab.start_backup()
    wait(qapp, lambda: not tab.busy())
    assert [item.backup for item in tab.batch.items] == ["pending"] * 3
    assert not any(drive.iterdir()) and finished == []
    assert "recording started" in tab.status.text()


def test_cancelling_the_folder_choice_changes_nothing(stack):
    tab, record, folders, finished = stack
    tab.choose_folder = lambda start: ""
    tab.start_backup()
    assert not tab.busy() and [item.backup for item in tab.batch.items] == ["pending"] * 3


def test_viewing_copies_are_queued_on_the_convert_tab_and_followed(stack, qapp):
    tab, record, folders, finished = stack
    convert = FakeConvertTab()
    tab.set_converter(convert)
    convert.refuse.add(str(folders[2]))
    tab.start_copies()
    assert [job.source for job in convert.jobs] == [str(folders[0]), str(folders[1])]
    assert "field order is not known" in tab.list.item(2).text()
    assert [item.conversion for item in tab.batch.items] == ["running", "running", "failed"]
    assert "2 viewing copies queued" in tab.status.text()

    tab.start_copies()  # pressing again does not queue the same tapes twice
    assert len(convert.jobs) == 2

    convert.jobs[0].state = "Done"
    tab.poll_copies()
    assert tab.batch.items[0].conversion == "done" and finished == []
    convert.jobs[1].state = "Failed: exit 1"
    tab.poll_copies()
    assert [item.conversion for item in tab.batch.items] == ["done", "failed", "failed"]
    assert finished == [("conversion", 1, 1)] and not tab.copy_timer.isActive()


def test_a_copy_removed_from_the_convert_queue_goes_back_to_waiting(stack):
    tab, record, folders, finished = stack
    convert = FakeConvertTab()
    tab.set_converter(convert)
    tab.start_copies()
    del convert.jobs[0]
    convert.jobs[0].state = "cancelled"
    tab.poll_copies()
    assert [item.conversion for item in tab.batch.items] == ["pending", "pending", "running"]


def test_without_a_convert_tab_the_reason_is_given(stack):
    tab, record, folders, finished = stack
    tab.start_copies()
    assert "not available" in tab.status.text()
