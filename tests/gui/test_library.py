"""The Library lists sessions of every age and never fails on damaged metadata."""

import json

import pytest
from PySide6.QtCore import QObject, Qt, Signal

from capture.recording import lifecycle
from capture.ui.main_window import LibraryTab


class FakeRecordTab(QObject):
    recorded = Signal(str, bool)

    def __init__(self, root):
        super().__init__()
        self.root = root
        self.output = None

    def busy(self):
        return False


def make_session(root, name, *, session=None, report=None, tape=None):
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "master.mkv").write_bytes(b"\x00" * 2048)
    for file_name, document in (("session.json", session), ("report.json", report), ("tape.json", tape)):
        if document is not None:
            (folder / file_name).write_text(document if isinstance(document, str) else json.dumps(document))
    return folder


PASSED = {
    "errors": [],
    "clean_exit": True,
    "stop": {"reason": "duration reached"},
    "capture_seconds": 60,
    "automatic_checks": "pass",
    "master": {"video": {}, "audio": {}},
}


@pytest.fixture
def library(qapp, tmp_path):
    root = tmp_path / "captures"
    root.mkdir()
    tab = LibraryTab(FakeRecordTab(root))
    yield tab, root
    tab.deleteLater()


def texts(tab):
    return {tab.list.item(row).text().split("\n")[0]: tab.list.item(row).text() for row in range(tab.list.count())}


def test_empty_and_missing_library_folders_show_nothing(qapp, tmp_path):
    tab = LibraryTab(FakeRecordTab(tmp_path / "does-not-exist"))
    assert tab.list.count() == 0


def test_legacy_sessions_are_discovered_with_separate_states(library):
    tab, root = library
    make_session(root, "ps2", session={"arguments": {"duration": 60}}, report=PASSED, tape={"tape": "PS2 test"})
    early = dict(PASSED, stop={"reason": "stop button"}, capture_seconds=20, automatic_checks="incomplete")
    make_session(root, "early", session={"arguments": {"duration": 3600}}, report=early, tape={"tape": "Holiday"})
    failed = dict(PASSED, errors=["Decoded master differs."], automatic_checks="fail")
    make_session(root, "bad", session={"arguments": {"duration": 60}}, report=failed, tape={"tape": "Bad"})
    (root / "not-a-session").mkdir()
    tab.refresh()
    found = texts(tab)
    assert set(found) == {"PS2 test", "Holiday", "Bad"}
    assert "Complete  ·  Checks passed" in found["PS2 test"]
    assert "Stopped early  ·  Checks passed" in found["Holiday"]
    assert "Checks failed" in found["Bad"]


def test_corrupted_metadata_is_listed_with_a_warning_instead_of_crashing(library):
    tab, root = library
    make_session(root, "damaged", session='{"arguments": {"dur', report="", tape="[]")
    make_session(root, "no-metadata")
    tab.refresh()
    found = texts(tab)
    assert set(found) == {"damaged", "no-metadata"}
    assert "session.json is damaged" in found["damaged"]
    assert "Checks passed" not in found["damaged"]
    assert "Not checked yet" in found["no-metadata"]


def test_session_recorded_with_the_state_model_shows_its_stored_states(library):
    tab, root = library
    folder = make_session(root, "new", session=lifecycle.new_session_document({"arguments": {"duration": 0}}))
    lifecycle.write_tape(folder, {"tape": "Wedding 1994"})
    report = lifecycle.stamp_report(dict(PASSED, stop={"reason": "stop button"}))
    lifecycle.recording_finished(folder, report, 0)
    lifecycle.checking_started(folder)
    lifecycle.checking_finished(folder, report)
    tab.record.recorded.emit(str(folder), True)  # the Library refreshes itself after a recording
    found = texts(tab)
    assert "Complete  ·  Checks passed" in found["Wedding 1994"]
    assert tab.list.item(0).data(Qt.ItemDataRole.UserRole) == str(folder)
