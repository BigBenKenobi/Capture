"""The Library tab: find, describe and look after recordings.

The list is built from ``capture.library.index.LibraryIndex`` (search, sort,
filter; rebuildable from the recording folders at any time) and each row's
state line comes from ``capture.metadata.session.load_session``, so the five
states read exactly as they do elsewhere in the app.  Tape details are edited
in the panel on the right and saved to ``tape.json``.  Nothing here writes to
a master, and removing a recording only moves its folder to the library's
trash folder.
"""

from __future__ import annotations

import logging
import queue
import threading
from dataclasses import fields
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from ..library import actions
from ..library.index import LibraryIndex, SessionRecord
from ..library.layout import SessionPaths
from ..library.thumbnails import make_thumbnail
from ..metadata.session import load_session
from ..metadata.states import IntegrityState
from ..metadata.tape import TapeMetadata, load_tape, save_tape, validate
from ..recovery import container_state, recovered_copy
from .archive_actions import ArchiveActions
from .recheck_reminder import RecheckReminder

log = logging.getLogger("capture.library")

SORTS = (
    ("Newest first", "digitised", True),
    ("Oldest first", "digitised", False),
    ("Name", "name", False),
    ("Date recorded", "date", False),
    ("Longest first", "duration", True),
    ("Largest first", "size", True),
)
FILTERS = (
    ("All recordings", {}),
    ("Checks passed", {"integrity_state": "passed"}),
    ("Checks failed", {"integrity_state": "failed"}),
    ("Not checked yet", {"integrity_state": ("pending", "checking", "inconclusive")}),
    ("Stopped early or interrupted", {"recording_state": ("stopped_early", "interrupted", "recovered")}),
    ("Signal problems", {"signal_quality_state": ("warnings", "severe_problems")}),
    ("Not backed up", {"archive_state": ("local_only", "backup_pending", "verification_failed")}),
    ("Backed up", {"archive_state": ("backed_up", "verified")}),
    ("Has exports or copies", {"has_derivatives": True}),
    ("Has metadata problems", {"has_problems": True}),
)
TEXT_FIELDS = (
    ("label", "Tape label", "What is written on the tape"),
    ("title", "Title", "A title for the recording"),
    ("recording_date", "Date recorded", "YYYY, YYYY-MM or YYYY-MM-DD"),
    ("approximate_date", "Approximate date", "For example: summer 1994"),
    ("people", "People", "Names separated by commas"),
    ("location", "Location", ""),
    ("tags", "Tags", "Separated by commas"),
    ("tape_format", "Tape format", "VHS, S-VHS, VHS-C, Video8…"),
    ("tape_condition", "Tape condition", ""),
    ("recording_mode", "Recording mode", "SP, LP or EP"),
    ("playback_deck", "Playback deck", ""),
    ("capture_device", "Capture device", ""),
)
LONG_FIELDS = (("description", "Description"), ("operator_notes", "Operator notes"))
LIST_FIELDS = ("people", "tags")
REASONS = {"tape_id": "same tape", "checksum": "identical master", "content": "master looks identical"}


def playable_master(folder: Path | str) -> Path:
    """The file to hand to a video player: the master, or its recovered copy when it was never finished."""
    master = SessionPaths(folder).master
    if container_state(master)["state"] != "finalized":
        return recovered_copy(folder) or master
    return master


def human_bytes(count: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if count < 1000 or unit == "TB":
            return f"{count:.1f} {unit}" if unit != "B" else f"{int(count)} B"
        count /= 1000
    return ""


def clock(seconds: float | None) -> str:
    if seconds is None:
        return "length unknown"
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def dot(colour: str, picture: QPixmap | None = None) -> QIcon:
    """A status dot, drawn over the thumbnail when there is one."""
    pixmap = QPixmap(96, 72)
    pixmap.fill(QColor("#0c0d10"))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    if picture is not None and not picture.isNull():
        painter.drawPixmap(0, 0, picture.scaled(96, 72, Qt.AspectRatioMode.IgnoreAspectRatio))
    painter.setBrush(QColor(colour))
    painter.setPen(QColor("#101114"))
    painter.drawEllipse(4, 4, 14, 14)
    painter.end()
    return QIcon(pixmap)


class Thumbnailer(QObject):
    """Makes missing thumbnails one at a time, at low priority, never while recording."""

    made = Signal(str)

    def __init__(self, is_recording):
        super().__init__()
        self.is_recording = is_recording
        self.jobs: queue.Queue[str | None] = queue.Queue()
        self.asked: set[str] = set()
        self.thread = threading.Thread(target=self.run, name="library-thumbnails", daemon=True)
        self.thread.start()

    def want(self, session: str) -> None:
        if session not in self.asked:
            self.asked.add(session)
            self.jobs.put(session)

    def run(self) -> None:
        while (session := self.jobs.get()) is not None:
            if self.is_recording():
                self.asked.discard(session)  # try again on a later refresh
                continue
            try:
                if make_thumbnail(session):
                    self.made.emit(session)
            except Exception:  # a broken recording must not stop the others
                log.exception("Thumbnail failed for %s", session)

    def close(self) -> None:
        self.jobs.put(None)


class LibraryTab(QWidget):
    """``record`` is the Record tab (``root``, ``output``, ``busy()``, ``recorded`` signal)."""

    edit_requested = Signal(str)

    def __init__(self, record):
        super().__init__()
        self.record = record
        self.index: LibraryIndex | None = None
        self.records: dict[str, SessionRecord] = {}
        self.tape: TapeMetadata | None = None
        self.ask = lambda text: QMessageBox.question(self, "Capture", text) == QMessageBox.StandardButton.Yes
        self.ask_text = lambda title, label, value="": QInputDialog.getText(self, title, label, text=value)
        self.open_url = QDesktopServices.openUrl
        self.thumbnailer = Thumbnailer(lambda: bool(self.record.busy()))
        self.thumbnailer.made.connect(lambda _: self.refresh(rescan=False))

        self.search = QLineEdit()
        self.search.setPlaceholderText("Search labels, titles, people, places, tags and notes")
        self.search.setAccessibleName("Search recordings")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda _: self.refresh(rescan=False))
        self.sorting = QComboBox()
        self.sorting.setAccessibleName("Sort recordings")
        for label, *_ in SORTS:
            self.sorting.addItem(label)
        self.sorting.currentIndexChanged.connect(lambda _: self.refresh(rescan=False))
        self.filtering = QComboBox()
        self.filtering.setAccessibleName("Filter recordings")
        for label, _ in FILTERS:
            self.filtering.addItem(label)
        self.filtering.currentIndexChanged.connect(lambda _: self.refresh(rescan=False))
        find = QHBoxLayout()
        find.addWidget(self.search, 1)
        find.addWidget(self.filtering)
        find.addWidget(self.sorting)

        self.list = QListWidget()
        self.list.setAccessibleName("Recordings")
        self.list.setIconSize(QSize(96, 72))
        self.list.itemDoubleClicked.connect(self.play)
        self.list.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.list.setWordWrap(True)
        self.list.currentItemChanged.connect(lambda *_: self.show_details())

        self.buttons = QHBoxLayout()
        for text, tip, action in (
            ("Play master", "Open the recording in your video player", lambda: self.play(self.list.currentItem())),
            ("Open folder", "Show the recording's files", self.open_folder),
            ("Edit…", "Mark, split and export programmes", self.request_edit),
            ("Rename…", "Change the tape's label", self.rename),
            ("Remove…", "Move this recording out of the library (nothing is deleted)", self.remove),
            (
                "Removed recordings…",
                "Put a removed recording back, or delete it for good to free its disk space",
                self.removed_recordings,
            ),
        ):
            self.buttons.addWidget(self.button(text, tip, action))
        self.buttons.addStretch()
        for text, tip, action in (
            ("Find duplicates", "Look for the same tape recorded or copied twice", self.find_duplicates),
            ("Rebuild index", "Read every recording folder again from scratch", lambda: self.refresh(rebuild=True)),
            ("Refresh", "Look for new and changed recordings", self.refresh),
        ):
            self.buttons.addWidget(self.button(text, tip, action))

        self.summary = QLabel("Select a recording to see and edit its details.")
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.inputs: dict[str, QLineEdit | QPlainTextEdit] = {}
        form = QFormLayout()
        for name, label, hint in TEXT_FIELDS:
            box = QLineEdit()
            box.setPlaceholderText(hint)
            box.setAccessibleName(label)
            self.inputs[name] = box
            form.addRow(label, box)
        for name, label in LONG_FIELDS:
            area = QPlainTextEdit()
            area.setAccessibleName(label)
            area.setFixedHeight(64)
            self.inputs[name] = area
            form.addRow(label, area)
        self.save_details = self.button("Save details", "Save these details beside the recording", self.save_tape)
        panel = QWidget()
        side = QVBoxLayout(panel)
        side.addWidget(self.summary)
        side.addLayout(form)
        side.addStretch()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(panel)
        self.details = panel
        # The button stays in view below the scrolling form; it used to sit under the last field,
        # out of sight on most screens.
        right = QWidget()
        right_column = QVBoxLayout(right)
        right_column.setContentsMargins(0, 0, 0, 0)
        right_column.addWidget(scroll, 1)
        right_column.addWidget(self.save_details, alignment=Qt.AlignmentFlag.AlignRight)

        left = QWidget()
        column = QVBoxLayout(left)
        column.setContentsMargins(0, 0, 0, 0)
        column.addLayout(find)
        column.addWidget(self.list, 1)
        split = QSplitter()
        split.addWidget(left)
        split.addWidget(right)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.addWidget(split, 1)
        layout.addLayout(self.buttons)
        # Check and back-up controls for the selected recording (capture.ui.archive_actions).
        self.archive = ArchiveActions(self, getattr(record, "settings", None))
        # Appears only when stored recordings are due to be checked again.
        self.recheck = RecheckReminder(self)
        layout.addWidget(self.recheck)
        layout.addWidget(self.archive)
        layout.addWidget(self.status)
        record.recorded.connect(lambda *_: self.refresh())
        self.details.setEnabled(False)
        self.refresh()

    def button(self, text: str, tip: str, action) -> QPushButton:
        button = QPushButton(text)
        button.setToolTip(tip)
        button.clicked.connect(lambda: action())
        return button

    def add_action(self, button: QPushButton, position: int = 3) -> None:
        """Let the window add its own button (for example Convert) beside the others."""
        self.buttons.insertWidget(position, button)

    # ------------------------------------------------------------------ list
    def refresh(self, rescan: bool = True, rebuild: bool = False) -> None:
        selected = self.selected()
        root = Path(self.record.root)
        self.list.blockSignals(True)
        self.list.clear()
        if not root.is_dir():
            self.index, self.records = None, {}
            self.list.blockSignals(False)
            self.show_details()
            self.say("")
            return
        if self.index is None or Path(self.index.root) != root:
            self.index, rescan = LibraryIndex(root), True
        try:
            if rebuild:
                self.index.rebuild()
            elif rescan:
                self.index.rescan()
        except OSError as error:
            log.warning("Library scan failed: %s", error)
            self.say(f"The library folder could not be read: {error}", error=True)
        _, key, reverse = SORTS[max(self.sorting.currentIndex(), 0)]
        _, conditions = FILTERS[max(self.filtering.currentIndex(), 0)]
        found = self.index.filter(self.index.search(self.search.text()), **conditions)
        found = [r for r in found if SessionPaths(r.path).master.exists()]
        self.records = {record.path: record for record in found}
        for record in self.index.sort(key, reverse, found):
            self.list.addItem(self.row(record))
            if record.path == selected:
                self.list.setCurrentRow(self.list.count() - 1)
        self.list.blockSignals(False)
        self.show_details()
        missing = [r.display_name for r in self.index.missing()]
        note = f"{self.list.count()} of {len(self.index.records())} recordings shown."
        if missing:
            note += (
                f" Not found on this disk any more: {', '.join(missing)}. If they are on a drive that is"
                " unplugged, reconnect it. Otherwise “Rebuild index” forgets them."
            )
        if rebuild:
            note = "Index rebuilt from the recording folders. " + note
        self.say(note)

    def row(self, record: SessionRecord) -> QListWidgetItem:
        path = Path(record.path)
        # load_session never raises: damaged metadata is listed, not fatal.
        session = load_session(path, live=self.record.busy() and path == self.record.output)
        integrity = session.state.integrity
        colour = {IntegrityState.PASSED: "#66bb6a", IntegrityState.FAILED: "#ef5350"}.get(integrity, "#9a9ca3")
        if session.state.was_interrupted and integrity is not IntegrityState.FAILED:
            colour = "#ffa726"
        verdict = f"{session.state.summary()}  ·  {session.state.archive.label}"
        if session.problems:
            verdict += "  ·  ⚠ " + "; ".join(session.problems)
        master = SessionPaths(path).master
        when = datetime.fromtimestamp(master.stat().st_mtime).strftime("%d %b %Y, %H:%M")
        line = f"{when}  ·  {clock(record.duration_seconds)}  ·  {human_bytes(master.stat().st_size)}  ·  {verdict}"
        kinds = sorted({Path(d["name"]).suffix[1:].upper() for d in record.derivatives})
        if kinds:
            line += f"  ·  copies: {', '.join(kinds)}"
        if record.tags:
            line += "\n" + "  ".join(f"#{tag}" for tag in record.tags)
        picture = None
        thumbnail = SessionPaths(path).find("thumbnail.jpg")
        if thumbnail is not None:
            picture = QPixmap(str(thumbnail))
        elif not self.record.busy():
            self.thumbnailer.want(record.path)
        item = QListWidgetItem(dot(colour, picture), f"{session.name}\n{line}")
        item.setData(Qt.ItemDataRole.UserRole, record.path)
        return item

    def selected(self) -> str | None:
        item = self.list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    # --------------------------------------------------------------- details
    def show_details(self) -> None:
        path = self.selected()
        record = self.records.get(path) if path else None
        self.details.setEnabled(record is not None)
        if record is None or path is None:
            self.tape = None
            self.summary.setText("Select a recording to see and edit its details.")
            for box in self.inputs.values():
                box.clear() if isinstance(box, QLineEdit) else box.setPlainText("")
            return
        self.tape = load_tape(path)
        for name, box in self.inputs.items():
            value = getattr(self.tape, name)
            text = ", ".join(value) if name in LIST_FIELDS else str(value or "")
            box.setText(text) if isinstance(box, QLineEdit) else box.setPlainText(text)
        states = "  ·  ".join(
            f"{label}: {value.replace('_', ' ')}"
            for label, value in (
                ("Recording", record.recording_state),
                ("Checks", record.integrity_state),
                ("Signal", record.signal_quality_state),
                ("Sound sync", record.physical_sync_state),
                ("Backup", record.archive_state),
            )
        )
        lines = [
            f"<b>{record.display_name}</b> ({record.folder})",
            f"{clock(record.duration_seconds)}  ·  master {human_bytes(record.master_size or 0)}"
            f"  ·  folder {human_bytes(record.total_size)}",
            states,
        ]
        if record.edits:
            lines.append("Edit lists: " + ", ".join(e for e in record.edits if e != "bookmarks"))
        if record.derivatives:
            lines.append("Copies: " + ", ".join(f"{d['name']} ({human_bytes(d['size'])})" for d in record.derivatives))
        if record.conversion_count:
            lines.append(f"Conversions recorded: {record.conversion_count}")
        if self.tape.part:
            lines.append(f"Part {self.tape.part}; other parts: {', '.join(self.tape.related_parts) or 'none listed'}")
        for problem in [*record.problems, *([self.tape.problem] if self.tape.problem else [])]:
            lines.append(f"<span style='color:#ffa726'>⚠ {problem}</span>")
        self.summary.setText("<br>".join(lines))

    def save_tape(self) -> bool:
        path = self.selected()
        if not path or self.tape is None:
            return False
        known = {f.name for f in fields(TapeMetadata)}
        for name, box in self.inputs.items():
            text = (box.text() if isinstance(box, QLineEdit) else box.toPlainText()).strip()
            if name in known:
                value = [part.strip() for part in text.split(",") if part.strip()] if name in LIST_FIELDS else text
                setattr(self.tape, name, value)
        problems = validate(self.tape)
        if problems:
            self.say("Not saved. " + " ".join(problems), error=True)
            return False
        try:
            save_tape(path, self.tape)
        except OSError as error:
            self.say(f"The details could not be saved: {error}", error=True)
            return False
        self.refresh()
        self.say("Details saved beside the recording.")
        return True

    # --------------------------------------------------------------- actions
    def play(self, item) -> None:
        if item:
            folder = item.data(Qt.ItemDataRole.UserRole)
            # An interrupted master cannot be seeked in by most players; its recovered copy can.
            self.open_url(QUrl.fromLocalFile(str(playable_master(folder))))

    def open_folder(self) -> None:
        if path := self.selected():
            self.open_url(QUrl.fromLocalFile(path))

    def request_edit(self) -> None:
        if path := self.selected():
            self.edit_requested.emit(path)

    def is_live(self, path: str) -> bool:
        return bool(self.record.busy() and self.record.output and Path(path) == Path(self.record.output))

    def rename(self) -> None:
        path = self.selected()
        if not path:
            return
        current = load_tape(path).label or Path(path).name
        label, accepted = self.ask_text("Rename", "Tape label:", current)
        if not accepted or not label.strip():
            return
        try:
            actions.rename_tape(path, label.strip())
        except (actions.LibraryActionError, OSError) as error:
            self.say(str(error), error=True)
            return
        self.refresh()
        self.say("Renamed. The folder and the recording itself were not changed.")

    def remove(self) -> None:
        path = self.selected()
        if not path:
            return
        name = Path(path).name
        if self.is_live(path):
            self.say("This recording is being made right now and cannot be removed.", error=True)
            return
        record = self.records.get(path)
        backed_up = record is not None and record.archive_state in ("backed_up", "verified")
        if not backed_up and not self.ask(
            f"{name} has no verified backup, so this may be the only copy.\n\n"
            "Removing it moves the folder to the library's trash folder; nothing is deleted. Continue?"
        ):
            return
        typed, accepted = self.ask_text(
            "Remove from library", f"Type the folder name to move it to the trash folder:\n{name}"
        )
        if not accepted:
            return
        try:
            moved = actions.remove_from_library(path, typed.strip(), allow_unbacked=not backed_up)
        except (actions.LibraryActionError, OSError) as error:
            self.say(str(error), error=True)
            return
        log.info("Moved %s to %s", path, moved)
        self.refresh()
        if self.index is not None:  # It was removed on purpose: do not report it as a lost drive.
            self.index.forget(name)
            self.refresh(rescan=False)
        self.say(
            f"Removed “{name}” from the library. Nothing was deleted and it still uses its disk space. "
            "“Removed recordings…” puts it back or deletes it for good."
        )

    def removed_recordings(self) -> None:
        """Put a removed recording back, or delete it for good (the only place Capture deletes a master)."""
        root = Path(self.record.root)
        entries = actions.list_trash(root) if root.is_dir() else []
        if not entries:
            self.say("There are no removed recordings.")
            return
        labels = {}
        for entry in entries:
            size = sum(f.stat().st_size for f in entry.rglob("*") if f.is_file() and not f.is_symlink())
            removed = datetime.fromtimestamp(entry.stat().st_mtime).strftime("%d %b %Y")
            folder_name = actions.original_name(entry)
            meta = load_tape(entry)
            tape = meta.title or meta.label
            title = f"{tape} ({folder_name})" if tape and tape != folder_name else folder_name
            label = f"{title}  ·  removed {removed}  ·  {human_bytes(size)}"
            while label in labels:
                label += " "
            labels[label] = entry
        total = sum(f.stat().st_size for e in entries for f in e.rglob("*") if f.is_file() and not f.is_symlink())
        picked = self.choose(
            "Removed recordings",
            f"{len(entries)} removed recording{'s' if len(entries) != 1 else ''} using {human_bytes(total)}. "
            "Choose one:",
            list(labels),
        )
        if picked not in labels:
            return
        entry = labels[picked]
        name = actions.original_name(entry)
        put_back, delete = "Put it back in the library", "Delete it for good (cannot be undone)"
        action = self.choose("Removed recordings", f"What should happen to “{name}”?", [put_back, delete])
        try:
            if action == put_back:
                restored = actions.restore_from_trash(entry)
                log.info("Restored %s to %s", entry, restored)
                self.refresh()
                self.say(f"“{restored.name}” is back in the library.")
            elif action == delete:
                typed, accepted = self.ask_text(
                    "Delete for good",
                    f"This deletes the master and everything else in the folder. It cannot be undone.\n"
                    f"Type the recording's name to delete it:\n{name}",
                )
                if not accepted:
                    return
                actions.delete_permanently(entry, typed.strip())
                log.warning("Deleted for good: %s", entry)
                self.say(f"“{name}” was deleted for good.")
        except (actions.LibraryActionError, OSError) as error:
            self.say(str(error), error=True)

    def choose(self, title: str, label: str, options: list[str]) -> str | None:
        text, accepted = QInputDialog.getItem(self, title, label, options, 0, False)
        return text if accepted else None

    def find_duplicates(self) -> None:
        if self.index is None:
            return
        groups = actions.find_duplicates(self.index.records())
        if not groups:
            self.say("No duplicate recordings found.")
            return
        found = [f"{' and '.join(g.folders)} ({REASONS.get(g.reason, g.reason)})" for g in groups]
        self.say("Possible duplicates: " + "; ".join(found) + ".", error=True)

    def say(self, text: str, error: bool = False) -> None:
        self.status.setStyleSheet("color:#ffa726;" if error else "")
        self.status.setText(text)

    def shutdown(self) -> None:
        self.thumbnailer.close()
        self.archive.shutdown()  # a partly written backup file is removed; finished ones stay
