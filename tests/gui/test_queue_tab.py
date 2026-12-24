"""The Queue tab lines tapes up, follows the recorder and writes each tape's details."""

import json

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
    saved = Signal(str)

    def __init__(self, root):
        super().__init__()
        self.root = root
        self.output = None
        self.tape = QLineEdit()
        self.bridge = FakeBridge()
        self.recording = False

    def busy(self):
        return self.recording

    def record(self, passed=True, report=REPORT):
        """Do what the real Record tab does for one tape, as far as the queue can see."""
        self.output = self.root / f"{self.tape.text().lower().replace(' ', '-')}-2026-12-22_1000"
        self.output.mkdir(parents=True)
        self.recording = True
        self.bridge.phase.emit("recording")
        (self.output / "master.mkv").write_bytes(b"\x00" * 64)
        (self.output / "tape.json").write_text(json.dumps({"tape": self.tape.text(), "checks": "pass"}))
        if report is not None:
            (self.output / "report.json").write_text(json.dumps(report))
        self.recording = False
        self.recorded.emit(str(self.output), passed)
        return self.output


@pytest.fixture
def queue(qapp, tmp_path):
    record = FakeRecordTab(tmp_path / "captures")
    tab = QueueTab(record)
    yield tab, record
    tab.deleteLater()


def rows(tab):
    return [tab.list.item(row).text() for row in range(tab.list.count())]


def test_nothing_is_created_until_a_tape_is_added(queue, tmp_path):
    tab, record = queue
    assert not (tmp_path / "captures").exists() and tab.list.count() == 0
    assert record.tape.text() == ""


def test_a_stack_of_tapes_is_worked_through_in_order(queue):
    tab, record = queue
    tab.inputs["tape_format"].setText("VHS")
    tab.inputs["tags"].setText("family, attic box")
    tab.save_template()
    tab.names.setText("Wedding 1994, Holiday")
    tab.add_names()
    tab.count.setValue(2)
    tab.add_numbered()
    assert [row.split("\n")[0] for row in rows(tab)] == ["Wedding 1994", "Holiday", "Tape-001", "Tape-002"]
    assert record.tape.text() == "Wedding 1994", "the first tape is ready on the Record tab"

    first = record.record()
    assert "Recorded" in rows(tab)[0] and "checks done" in rows(tab)[0]
    stored = json.loads((first / "tape.json").read_text())
    assert stored["tape"] == "Wedding 1994" and stored["checks"] == "pass"
    assert stored["tape_format"] == "VHS" and stored["tags"] == ["family", "attic box"] and stored["tape_id"]
    assert record.tape.text() == "Holiday", "the next tape is filled in while checks may still be pending elsewhere"

    record.record(passed=False)
    assert "checks FAILED" in rows(tab)[1]
    assert record.tape.text() == "Tape-001"
    assert "2 tapes recorded of 4" in tab.summary.text() and "Holiday: verification failed" in tab.summary.text()


def test_the_queue_survives_a_restart(queue, tmp_path):
    tab, record = queue
    tab.names.setText("A, B")
    tab.add_names()
    record.record()
    again = QueueTab(FakeRecordTab(tmp_path / "captures"))
    try:
        assert [row.split("\n")[0] for row in rows(again)] == ["A", "B"]
        assert "Recorded" in rows(again)[0] and "Waiting" in rows(again)[1]
        assert again.inputs["tape_format"].text() == ""
    finally:
        again.deleteLater()


def test_recording_something_else_leaves_the_queue_alone(queue):
    tab, record = queue
    tab.names.setText("Queued tape")
    tab.add_names()
    record.tape.setText("Something else")
    record.record()
    assert "Waiting" in rows(tab)[0]


def test_a_second_part_shares_the_tape_identity(queue):
    tab, record = queue
    tab.names.setText("Long tape")
    tab.add_names()
    first = record.record()
    tab.list.setCurrentRow(0)
    tab.add_part()
    assert [row.split("\n")[0] for row in rows(tab)] == ["Long tape", "Long tape-part-02"]
    assert record.tape.text() == "Long tape-part-02"
    second = record.record()
    one, two = (json.loads((folder / "tape.json").read_text()) for folder in (first, second))
    assert one["tape_id"] == two["tape_id"]
    assert (one["part"], two["part"]) == (1, 2)
    assert one["related_parts"] == [second.name] and two["related_parts"] == [first.name]


def test_an_interrupted_recording_is_marked_and_can_be_retried(queue):
    tab, record = queue
    tab.names.setText("Fragile")
    tab.add_names()
    record.record(passed=False, report=None)
    assert "Interrupted" in rows(tab)[0]
    assert "Fragile: recording interrupted" in tab.summary.text()
    tab.list.setCurrentRow(0)
    tab.use_selected()
    assert record.tape.text() == "Fragile"


def test_mistakes_are_explained(queue):
    tab, record = queue
    tab.names.setText("Same, same")
    tab.add_names()
    assert "already in this batch" in tab.status.text()
    tab.list.setCurrentRow(0)
    tab.ask_text = lambda title, label, value="": ("Renamed", True)
    tab.rename()
    assert rows(tab)[0].startswith("Renamed") and record.tape.text() == "Renamed"
    tab.move(1)
    tab.remove()
    assert tab.list.count() == 0


def test_the_queue_moves_on_when_the_file_is_saved_not_when_its_check_ends(queue):
    tab, record = queue
    tab.names.setText("Long tape, Next tape")
    tab.add_names()
    folder = record.root / "long-tape-2026-12-22_1000"
    record.output = folder
    folder.mkdir(parents=True)
    record.bridge.phase.emit("recording")
    (folder / "master.mkv").write_bytes(b"\x00" * 64)
    (folder / "tape.json").write_text(json.dumps({"tape": "Long tape", "checks": "pending"}))
    (folder / "report.json").write_text(
        json.dumps({key: value for key, value in REPORT.items() if key != "automatic_checks"})
    )
    record.saved.emit(str(folder))  # the check of a three hour tape can run for a long time after this
    assert "Recorded" in rows(tab)[0] and "checks waiting" in rows(tab)[0]
    assert record.tape.text() == "Next tape", "the next tape is ready straight away"
    record.recorded.emit(str(folder), True)
    assert "checks done" in rows(tab)[0]
    assert record.tape.text() == "Next tape"


def test_a_recording_that_never_started_is_not_listed_as_recorded(queue):
    tab, record = queue
    tab.names.setText("Busy device, Next tape")
    tab.add_names()
    folder = record.root / "busy-device-2026-12-22_1000"
    record.output = folder
    folder.mkdir(parents=True)
    record.bridge.phase.emit("recording")
    (folder / "report.json").write_text(json.dumps({"errors": ["FFmpeg exited"], "clean_exit": False}))
    record.recorded.emit(str(folder), False)
    assert "Interrupted" in rows(tab)[0]
    assert "did not start" in tab.status.text()
    assert record.tape.text() == "Busy device", "the same tape stays ready to try again"
