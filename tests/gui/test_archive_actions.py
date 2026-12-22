"""The Library's "Check files" and "Back up…" controls, driven offscreen."""

import json
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, Signal

from capture import archive
from capture.metadata.session import load_session
from capture.metadata.states import ArchiveState
from capture.recording import lifecycle
from capture.ui import archive_actions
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


@pytest.fixture
def library(qapp, settings, tmp_path):
    root = tmp_path / "captures"
    folder = root / "Tape-001"
    folder.mkdir(parents=True)
    (folder / "master.mkv").write_bytes(b"\x07" * 200_000)
    (folder / "source.framehash").write_text("hashes\n")
    document = lifecycle.new_session_document({"arguments": {}, "command": [], "synthetic": True})
    (folder / "session.json").write_text(json.dumps(document))
    report = {"errors": [], "clean_exit": True, "automatic_checks": "pass", "capture_seconds": 5, "stalls": []}
    lifecycle.recording_finished(folder, report, 5)
    lifecycle.checking_finished(folder, report)
    tab = LibraryTab(FakeRecordTab(root, settings))
    tab.list.setCurrentRow(0)
    tab.folder = folder
    yield tab
    tab.archive.shutdown()


def finish(qapp, tab):
    deadline = time.monotonic() + 20
    while tab.archive.running():
        assert time.monotonic() < deadline, "the archive job did not finish"
        qapp.processEvents()
        time.sleep(0.005)
    return tab.archive.status.text()


def test_library_row_shows_the_archive_state(library):
    assert "Local only" in library.list.item(0).text()


def test_first_check_creates_checksums_then_later_checks_compare(qapp, library):
    library.archive.check.click()
    assert "created now" in finish(qapp, library)
    assert "master.mkv" in archive.read_manifest(library.folder)

    library.archive.check.click()
    assert "Unchanged" in finish(qapp, library)
    assert library.archive.check.isEnabled() and not library.archive.bar.isVisible()

    data = bytearray((library.folder / "master.mkv").read_bytes())
    data[5] ^= 0xFF
    (library.folder / "master.mkv").write_bytes(data)
    library.archive.check.click()
    message = finish(qapp, library)
    assert "master.mkv (master) is modified" in message
    assert archive.last_verification(library.folder)["result"] == "failed"


def test_backup_button_copies_verifies_and_updates_the_row(qapp, library, tmp_path, settings):
    drive = tmp_path / "drive"
    drive.mkdir()
    library.archive.choose_destination = lambda: drive
    library.archive.backup.click()
    message = finish(qapp, library)
    assert "Backed up and verified" in message
    assert (drive / "Tape-001" / "master.mkv").read_bytes() == (library.folder / "master.mkv").read_bytes()
    assert load_session(library.folder).state.archive is ArchiveState.VERIFIED
    assert load_session(drive / "Tape-001").state.archive is ArchiveState.VERIFIED
    assert "Backup verified" in library.list.item(0).text()
    assert library.list.currentRow() == 0
    assert Path(settings.value("backup_root")) == drive


def test_cancelled_folder_choice_does_nothing(qapp, library):
    library.archive.choose_destination = lambda: None
    library.archive.backup.click()
    assert not library.archive.running()
    assert load_session(library.folder).state.archive is ArchiveState.LOCAL_ONLY


def test_unplugged_backup_drive_is_explained(qapp, library, tmp_path):
    library.archive.choose_destination = lambda: tmp_path / "unplugged"
    library.archive.backup.click()
    assert "not available" in finish(qapp, library)
    assert not (tmp_path / "unplugged").exists()
    assert "Backup pending" in library.list.item(0).text()


def test_nothing_starts_while_recording(qapp, library):
    library.record.recording = True
    library.archive.check.click()
    assert not library.archive.running()
    assert library.archive.status.text() == archive_actions.BUSY_RECORDING
    assert not (library.folder / "manifest.sha256").exists()


def test_job_stops_when_a_recording_starts(qapp, library, tmp_path, monkeypatch):
    drive = tmp_path / "drive"
    drive.mkdir()
    archive.generate_manifest(library.folder)
    real = archive.backup_session

    def recording_begins(*arguments, **options):
        library.record.recording = True
        return real(*arguments, **options)

    monkeypatch.setattr(archive, "backup_session", recording_begins)
    library.archive.choose_destination = lambda: drive
    library.archive.backup.click()
    assert "recording started" in finish(qapp, library)
    leftovers = [path.name for path in drive.rglob("*") if path.is_file()]
    assert leftovers == []


def test_no_selection_is_explained(qapp, library):
    library.list.setCurrentRow(-1)
    library.archive.check.click()
    assert library.archive.status.text() == "Select a recording first."
