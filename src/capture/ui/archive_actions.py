"""Library controls for archival checks and verified backups.

Both jobs only read the recording. They run on a worker thread so the window stays
responsive, and they stop themselves if a recording starts, because recording always has
priority over background work.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QLabel, QProgressBar, QPushButton, QWidget

from .. import archive
from ..recording import preservation

log = logging.getLogger("capture.archive")

GOOD, BAD, NOTE = "#66bb6a", "#ef5350", "#ffa726"
BUSY_RECORDING = "A recording is in progress. Checks and backups wait until it has finished."


def verify_job(folder: Path, on_bytes: Callable[[int], None], cancelled: Callable[[], bool]) -> tuple[str, str]:
    """Check a recording against its checksums; returns ``(colour, message)``."""
    created = archive.generate_manifest(folder, on_bytes=on_bytes, cancelled=cancelled).added
    if created and "master.mkv" in created:
        return NOTE, "This recording had no checksums yet. They have been created now; later checks compare to them."
    result = archive.verify_session(folder, on_bytes=on_bytes, cancelled=cancelled)
    if result.passed:
        return GOOD, f"✔ Unchanged: all {len(result.files)} checksummed files match."
    return BAD, "✘ " + result.summary()


def verify_many_job(
    folders: list[Path], on_bytes: Callable[[int], None], cancelled: Callable[[], bool]
) -> tuple[str, str]:
    """Check several recordings one after another; returns ``(colour, message)``.

    A problem with one recording never stops the others from being checked.
    """
    unchanged, problems = 0, []
    for folder in folders:
        try:
            result = archive.verify_session(folder, on_bytes=on_bytes, cancelled=cancelled)
        except archive.Cancelled:
            raise
        except (archive.ManifestError, OSError) as error:
            problems.append(f"{folder.name}: {error}")
            continue
        if result.passed:
            unchanged += 1
        else:
            problems.append(f"{folder.name}: {result.summary()}")
    if problems:
        text = f"✘ {len(problems)} of {len(folders)} recordings have a problem. " + " ".join(problems)
        return BAD, text + (f" The other {unchanged} are unchanged." if unchanged else "")
    return GOOD, f"✔ Unchanged: all {unchanged} recordings match their checksums."


def backup_job(
    folder: Path, destination: Path, on_bytes: Callable[[int], None], cancelled: Callable[[], bool]
) -> tuple[str, str]:
    """Back up a recording and verify the copy; returns ``(colour, message)``."""
    archive.generate_manifest(folder, cancelled=cancelled)  # Recordings from before checksums existed.
    try:
        result = archive.backup_session(folder, destination, on_bytes=on_bytes, cancelled=cancelled)
    finally:
        preservation.sync_archive_state(folder)
    if not result.passed:
        return BAD, "✘ The backup copy has a problem: " + result.verification.summary()
    try:
        archive.refresh_working_file(folder, destination)
    except (archive.BackupError, OSError) as error:
        log.warning("Could not refresh session.json in the backup of %s: %s", folder, error)
    return GOOD, (
        f"✔ Backed up and verified in {result.destination} "
        f"({len(result.copied)} copied, {len(result.already_present)} already there)."
    )


class ArchiveActions(QWidget):
    """A row with "Check files", "Back up…", a progress bar and the last result."""

    progressed = Signal(int)
    finished = Signal(str, str)  # colour, message
    completed = Signal()  # after the result is shown and the list refreshed

    def __init__(self, library, settings=None):
        super().__init__()
        self.library, self.settings = library, settings
        self.thread: threading.Thread | None = None
        self._cancel = False
        self.check = QPushButton("Check files")
        self.check.setToolTip("Compare this recording with the checksums made when it was captured")
        self.check.clicked.connect(self.start_check)
        self.backup = QPushButton("Back up…")
        self.backup.setToolTip("Copy this recording to another drive and verify the copy")
        self.backup.clicked.connect(self.start_backup)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setFixedWidth(160)
        self.bar.setVisible(False)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setAccessibleName("Archive result")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        for widget in (self.check, self.backup, self.bar):
            row.addWidget(widget)
        row.addWidget(self.status, 1)
        self.progressed.connect(self.bar.setValue)
        self.finished.connect(self._done)

    # ------------------------------------------------------------ starting

    def running(self) -> bool:
        return self.thread is not None

    def selected(self) -> Path | None:
        item = self.library.list.currentItem()
        return Path(item.data(Qt.ItemDataRole.UserRole)) if item else None

    def choose_destination(self) -> Path | None:
        start = str(self.settings.value("backup_root", "")) if self.settings is not None else ""
        chosen = QFileDialog.getExistingDirectory(self, "Choose the backup drive or folder", start)
        return Path(chosen) if chosen else None

    def _ready(self) -> Path | None:
        folder = self.selected()
        if folder is None:
            self._show(NOTE, "Select a recording first.")
        elif self.library.record.busy():
            self._show(NOTE, BUSY_RECORDING)
        elif not self.running():
            return folder
        return None

    def start_check(self):
        folder = self._ready()
        if folder is not None:
            self._start(folder, "Checking", lambda count, stop: verify_job(folder, count, stop), 1)

    def start_check_many(self, folders: list[Path]) -> bool:
        """Check several recordings in one go (the re-check reminder). False when it cannot start now."""
        folders = [Path(folder) for folder in folders]
        if not folders:
            return False
        if self.library.record.busy():
            self._show(NOTE, BUSY_RECORDING)
            return False
        if self.running():
            return False
        total = 0
        for folder in folders:
            try:
                total += archive.total_bytes(folder)
            except (archive.ManifestError, OSError):
                pass  # the check itself reports what is wrong with this one
        name = folders[0].name if len(folders) == 1 else f"{len(folders)} recordings"
        self._start(folders[0], "Checking", lambda count, stop: verify_many_job(folders, count, stop), 1, total, name)
        return True

    def start_backup(self):
        folder = self._ready()
        if folder is None:
            return
        destination = self.choose_destination()
        if destination is None:
            return
        if self.settings is not None:
            self.settings.setValue("backup_root", str(destination))
        # The master is read once from the recording and once back from the backup drive.
        self._start(folder, "Backing up", lambda count, stop: backup_job(folder, destination, count, stop), 2)

    def _start(self, folder: Path, verb: str, job, passes: int, total: int | None = None, name: str | None = None):
        if total is not None:
            total = max(1, total)
        else:
            try:
                total = max(1, archive.total_bytes(folder) * passes)
            except (archive.ManifestError, FileNotFoundError, OSError):
                master = folder / "master.mkv"
                total = max(1, master.stat().st_size * passes) if master.exists() else 1
        self._cancel = False
        self._show("", f"{verb} {name or folder.name}…")
        self.bar.setValue(0)
        self.bar.setVisible(True)
        self.check.setEnabled(False)
        self.backup.setEnabled(False)
        self.thread = threading.Thread(target=self._run, args=(folder, job, total), daemon=True)
        self.thread.start()

    # ------------------------------------------------------------ worker thread

    def _run(self, folder: Path, job, total: int):
        done = 0
        shown = -1

        def count(size: int):
            nonlocal done, shown
            done += size
            percent = min(99, done * 100 // total)
            if percent != shown:
                shown = percent
                self.progressed.emit(percent)

        def stop() -> bool:
            return self._cancel or self.library.record.busy()

        try:
            colour, message = job(count, stop)
        except archive.Cancelled:
            colour, message = (
                NOTE,
                (
                    "Stopped because a recording started. Nothing was lost; run it again afterwards."
                    if not self._cancel
                    else "Stopped."
                ),
            )
        except archive.SourceIntegrityError as error:
            colour, message = BAD, f"✘ Not backed up: {error}. The existing backup was left untouched."
        except archive.InsufficientSpace as error:
            colour, message = BAD, f"✘ {error}. Nothing in the backup was changed."
        except archive.NoMasters:
            colour, message = NOTE, "This folder has no master recording to protect."
        except (archive.BackupError, archive.ManifestError, OSError) as error:
            colour, message = BAD, f"✘ {error}"
        except Exception as error:  # noqa: BLE001 - always release the buttons and say what happened
            log.exception("Archive job failed for %s", folder)
            colour, message = BAD, f"✘ Unexpected error: {type(error).__name__}: {error}"
        log.info("Archive job for %s: %s", folder, message)
        self.finished.emit(colour, message)

    # ------------------------------------------------------------ results

    def _done(self, colour: str, message: str):
        thread, self.thread = self.thread, None
        if thread is not None:
            thread.join(timeout=5)
        self.bar.setVisible(False)
        self.check.setEnabled(True)
        self.backup.setEnabled(True)
        selected = self.selected()
        self.library.refresh()
        if selected is not None:  # Keep the same recording selected after the list is rebuilt.
            for row in range(self.library.list.count()):
                if self.library.list.item(row).data(Qt.ItemDataRole.UserRole) == str(selected):
                    self.library.list.setCurrentRow(row)
        self._show(colour, message)
        self.completed.emit()

    def _show(self, colour: str, message: str):
        self.status.setStyleSheet(f"color: {colour};" if colour else "")
        self.status.setText(message)

    def shutdown(self):
        """Stop a running job when the window closes; partial copies are removed by the job."""
        self._cancel = True
        if self.thread is not None:
            self.thread.join(timeout=10)
