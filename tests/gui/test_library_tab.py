"""Searching, sorting, filtering, describing and safely removing recordings from the Library."""

import json

import pytest
from PySide6.QtCore import QObject, Qt, Signal

from capture.ui.library_tab import LibraryTab


class FakeRecordTab(QObject):
    recorded = Signal(str, bool)

    def __init__(self, root):
        super().__init__()
        self.root = root
        self.output = None

    def busy(self):
        return False


def make_session(root, name, tape, size=2048, checks="pass", state=None):
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "master.mkv").write_bytes(bytes([len(name)]) * size)
    (folder / "tape.json").write_text(json.dumps(dict(tape, checks=checks)))
    report = {
        "errors": [] if checks == "pass" else ["Decoded master differs."],
        "clean_exit": True,
        "stop": {"reason": "duration reached"},
        "capture_seconds": size / 100,
        "automatic_checks": checks,
        "master": {"video": {}, "audio": {}},
    }
    (folder / "report.json").write_text(json.dumps(report))
    if state:
        (folder / "session.json").write_text(json.dumps({"schema_version": 1, "state": state}))
    return folder


@pytest.fixture
def library(qapp, tmp_path):
    root = tmp_path / "captures"
    root.mkdir()
    make_session(root, "Tape-001", {"tape": "Wedding", "people": ["Ann", "Bob"], "tags": ["family"]}, size=4096)
    make_session(root, "Tape-002", {"tape": "School play", "location": "Hobart"}, checks="fail")
    make_session(root, "Tape-003", {"tape": "Holiday 1994", "tags": ["family", "travel"]}, size=8192)
    tab = LibraryTab(FakeRecordTab(root))
    tab.opened = []
    tab.open_url = tab.opened.append
    yield tab, root
    tab.shutdown()
    tab.deleteLater()


def names(tab):
    return [tab.list.item(row).text().split("\n")[0] for row in range(tab.list.count())]


def select(tab, name):
    tab.list.setCurrentRow(names(tab).index(name))


def test_search_filter_and_sort(library):
    tab, _ = library
    assert sorted(names(tab)) == ["Holiday 1994", "School play", "Wedding"]
    tab.search.setText("bob")
    assert names(tab) == ["Wedding"]
    tab.search.setText("hobart")
    assert names(tab) == ["School play"]
    tab.search.setText("family")
    assert sorted(names(tab)) == ["Holiday 1994", "Wedding"]
    tab.search.setText("")
    tab.filtering.setCurrentIndex(tab.filtering.findText("Checks failed"))
    assert names(tab) == ["School play"]
    tab.filtering.setCurrentIndex(tab.filtering.findText("Checks passed"))
    assert sorted(names(tab)) == ["Holiday 1994", "Wedding"]
    tab.filtering.setCurrentIndex(0)
    tab.sorting.setCurrentIndex(tab.sorting.findText("Name"))
    assert names(tab) == ["Holiday 1994", "School play", "Wedding"]
    tab.sorting.setCurrentIndex(tab.sorting.findText("Largest first"))
    assert names(tab)[0] == "Holiday 1994"
    assert "3 of 3" in tab.status.text()


def test_details_are_edited_saved_and_survive_a_restart(library):
    tab, root = library
    assert not tab.details.isEnabled()
    select(tab, "Wedding")
    assert tab.details.isEnabled() and tab.inputs["people"].text() == "Ann, Bob"
    tab.inputs["title"].setText("Ann and Bob's wedding")
    tab.inputs["recording_date"].setText("1994-13-45")
    assert not tab.save_tape() and "Not saved" in tab.status.text()
    tab.inputs["recording_date"].setText("1994-03-12")
    tab.inputs["tags"].setText("family, wedding")
    tab.inputs["operator_notes"].setPlainText("Tracking adjusted at 12 minutes")
    assert tab.save_tape()
    stored = json.loads((root / "Tape-001" / "tape.json").read_text())
    assert stored["tape"] == "Wedding" and stored["checks"] == "pass", "keys other code reads are kept"
    assert stored["tags"] == ["family", "wedding"] and stored["schema_version"] == 1

    again = LibraryTab(FakeRecordTab(root))
    try:
        again.search.setText("tracking adjusted")
        assert names(again) == ["Ann and Bob's wedding"] or names(again) == ["Wedding"]
        again.list.setCurrentRow(0)
        assert again.inputs["recording_date"].text() == "1994-03-12"
    finally:
        again.shutdown()


def test_independent_states_are_shown(library):
    tab, root = library
    state = {"recording": "stopped_early", "integrity": "passed", "archive": "verified", "history": []}
    make_session(root, "Tape-004", {"tape": "Early stop"}, state=state)
    tab.refresh()
    select(tab, "Early stop")
    text = tab.summary.text()
    assert "Recording: stopped early" in text and "Checks: passed" in text and "Backup: verified" in text
    tab.filtering.setCurrentIndex(tab.filtering.findText("Backed up"))
    assert names(tab) == ["Early stop"]


def test_rename_changes_the_label_only(library):
    tab, root = library
    select(tab, "Wedding")
    tab.ask_text = lambda title, label, value="": ("Wedding 1994", True)
    tab.rename()
    assert "Wedding 1994" in names(tab)
    assert (root / "Tape-001" / "master.mkv").exists(), "the folder is not renamed"


def test_remove_needs_the_exact_name_and_deletes_nothing(library):
    tab, root = library
    master = (root / "Tape-002" / "master.mkv").read_bytes()
    select(tab, "School play")
    tab.ask = lambda text: False
    tab.remove()
    assert (root / "Tape-002").exists(), "declining the only-copy warning keeps it"
    tab.ask = lambda text: True
    tab.ask_text = lambda title, label, value="": ("tape-2", True)
    tab.remove()
    assert (root / "Tape-002").exists() and "exact name" in tab.status.text()
    tab.ask_text = lambda title, label, value="": ("Tape-002", True)
    tab.remove()
    assert not (root / "Tape-002").exists() and "School play" not in names(tab)
    moved = list((root / ".capture-trash").glob("Tape-002-*/master.mkv"))
    assert len(moved) == 1 and moved[0].read_bytes() == master
    assert "Nothing was deleted" in tab.status.text()


def test_rebuild_duplicates_and_opening(library):
    tab, root = library
    (root / ".capture-library-index.json").write_text("{broken")
    tab.refresh(rebuild=True)
    assert len(names(tab)) == 3 and "rebuilt" in tab.status.text()
    tab.find_duplicates()
    assert "No duplicate" in tab.status.text()
    copy = root / "Tape-001-copy"
    copy.mkdir()
    for name in ("master.mkv", "tape.json", "report.json"):
        (copy / name).write_bytes((root / "Tape-001" / name).read_bytes())
    tab.refresh()
    tab.find_duplicates()
    assert "Tape-001" in tab.status.text() and "Tape-001-copy" in tab.status.text()
    select(tab, "Holiday 1994")
    tab.open_folder()
    tab.play(tab.list.currentItem())
    assert [url.toLocalFile() for url in tab.opened] == [str(root / "Tape-003"), str(root / "Tape-003" / "master.mkv")]
    asked = []
    tab.edit_requested.connect(asked.append)
    tab.request_edit()
    assert asked == [str(root / "Tape-003")]
    assert tab.list.currentItem().data(Qt.ItemDataRole.UserRole) == str(root / "Tape-003")


def test_a_removed_recording_can_be_put_back_or_deleted_for_good(library):
    tab, root = library
    tab.removed_recordings()
    assert "no removed recordings" in tab.status.text()
    master = (root / "Tape-002" / "master.mkv").read_bytes()
    select(tab, "School play")
    tab.ask = lambda text: True
    tab.ask_text = lambda title, label, value="": ("Tape-002", True)
    tab.remove()
    assert "Removed recordings" in tab.status.text()
    tab.refresh()
    assert "Tape-002" not in tab.status.text() and "School play" not in tab.status.text(), (
        "not reported as a lost drive"
    )

    asked = []

    def choose(answers):
        answers = iter(answers)

        def pick(title, label, options):
            asked.append((label, options))
            answer = next(answers)
            return options[answer] if answer is not None else None

        return pick

    tab.choose = choose([0, 0])  # the only entry, then "put it back"
    tab.removed_recordings()
    assert "School play" in asked[0][1][0] and "1 removed recording" in asked[0][0]
    assert (root / "Tape-002" / "master.mkv").read_bytes() == master and "School play" in names(tab)
    assert not list((root / ".capture-trash").iterdir())

    select(tab, "School play")
    tab.remove()
    tab.choose = choose([0, 1])  # "delete it for good"
    tab.ask_text = lambda title, label, value="": ("wrong", True)
    tab.removed_recordings()
    assert list((root / ".capture-trash").iterdir()), "a wrong name deletes nothing"
    tab.ask_text = lambda title, label, value="": ("Tape-002", True)
    tab.choose = choose([0, 1])
    tab.removed_recordings()
    assert not list((root / ".capture-trash").iterdir()) and "deleted for good" in tab.status.text()
    tab.choose = choose([None])
    tab.removed_recordings()
