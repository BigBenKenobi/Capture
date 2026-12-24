"""The Edit tab: mark, split and export programmes without touching the master.

All decisions go through ``capture.editing.editor.Editor`` (undoable, saved as
edit lists in the session's ``edits/`` folder).  Pictures for navigation are
decoded one frame at a time by a background FFmpeg; indexing, the waveform
and exports also run in the background so the window never blocks, and all of
them run at low priority because recording comes first.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QKeySequence, QPainter, QPen, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..editing.editor import Editor
from ..editing.edl import EditError
from ..editing.export import ExportResult, export_batch
from ..editing.frames import MICRO, FrameIndex, MasterError, MasterInfo, load_frame_index, probe_master
from ..editing.timeline import TimelineView, frame_to_timecode, next_marker, previous_marker, timecode_to_frame
from ..editing.waveform import Waveform, build_waveform
from ..library.layout import SessionPaths

log = logging.getLogger("capture.editing")

PROGRAMME_COLOURS = ("#42a5f5", "#66bb6a", "#ffa726", "#ab47bc", "#26c6da", "#ec407a")


class Signals(QObject):
    loaded = Signal(str, object, object)  # session path, MasterInfo, FrameIndex
    waveform = Signal(str, object)
    failed = Signal(str, str)
    frame = Signal(str, int, QImage)
    export_progress = Signal(str, float)
    exported = Signal(str, object)  # session path, list[ExportResult]


class FrameGrabber:
    """Decodes single frames in the background; only the newest request is served."""

    def __init__(self, signals: Signals):
        self.signals = signals
        self.wanted: tuple[str, int, int, MasterInfo] | None = None
        self.wake = threading.Event()
        self.closed = False
        self.thread = threading.Thread(target=self.run, name="edit-frame-grabber", daemon=True)
        self.thread.start()

    def request(self, session: Path, frame: int, time_us: int, info: MasterInfo) -> None:
        self.wanted = (str(session), frame, time_us, info)
        self.wake.set()

    def close(self) -> None:
        self.closed = True
        self.wake.set()

    def run(self) -> None:
        while True:
            self.wake.wait()
            self.wake.clear()
            if self.closed:
                return
            request, self.wanted = self.wanted, None
            if request is None:
                continue
            session, frame, time_us, info = request
            position = max(time_us - info.frame_us // 2 - info.start_us, 0)
            command = ["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{position / MICRO:.6f}", "-i", str(info.path),
                       "-map", "0:v:0", "-frames:v", "1", "-vf", "scale=768:576:flags=fast_bilinear",
                       "-f", "image2pipe", "-c:v", "ppm", "-"]  # fmt: skip
            if shutil.which("nice"):
                command = ["nice", "-n", "5", *command]
            try:
                data = subprocess.run(command, capture_output=True, check=False, timeout=30).stdout
            except (OSError, subprocess.SubprocessError) as error:
                log.warning("Could not decode frame %s: %s", frame, error)
                continue
            image = QImage.fromData(data, "PPM")
            if not image.isNull() and not self.closed:
                self.signals.frame.emit(session, frame, image)


class TimelineWidget(QWidget):
    """Waveform, programmes, bookmarks and playhead.  Click to seek, wheel to zoom."""

    seek = Signal(int)

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(110)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.view = TimelineView(total_frames=1, width=1000)
        self.editor: Editor | None = None
        self.index: FrameIndex | None = None
        self.wave: Waveform | None = None
        self.marks: tuple[int | None, int | None] = (None, None)
        self.selected: str | None = None
        self.setToolTip("Click to move. Scroll to zoom in and out. Shift and scroll to move along the tape.")

    def set_recording(self, editor: Editor | None, index: FrameIndex | None) -> None:
        self.editor, self.index, self.wave = editor, index, None
        self.view = TimelineView(total_frames=index.count if index else 1, width=max(self.width(), 1))
        self.update()

    def resizeEvent(self, event) -> None:
        self.view.resize(self.width())

    def mousePressEvent(self, event) -> None:
        self._seek_to(event.position().x())

    def mouseMoveEvent(self, event) -> None:
        if event.buttons() & Qt.MouseButton.LeftButton:
            self._seek_to(event.position().x())

    def _seek_to(self, x: float) -> None:
        if self.index:
            self.seek.emit(self.view.frame_at(x))

    def wheelEvent(self, event) -> None:
        steps = event.angleDelta().y() / 120 or event.angleDelta().x() / 120
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            self.view.scroll(-steps * self.view.visible_frames / 10)
        else:
            self.view.zoom(1.5**steps, around_frame=self.view.start + event.position().x() * self.view.frames_per_pixel)
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        width, height = self.width(), self.height()
        painter.fillRect(self.rect(), QColor("#15161a"))
        if not self.index or not self.editor:
            painter.setPen(QColor("#9a9ca3"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Choose a recording to edit")
            return
        view, index = self.view, self.index
        band = height - 34
        if self.wave is not None and len(self.wave):
            first, last = index.time_of(int(view.start)), index.time_of(min(int(view.end), index.count))
            painter.setPen(QColor("#4a6b7c"))
            middle = 30 + band / 2
            for x, (low, high) in enumerate(self.wave.columns(first, last, width)):
                painter.drawLine(x, int(middle - high / 32768 * band / 2), x, int(middle - low / 32768 * band / 2))
        for number, programme in enumerate(self.editor.document.programmes):
            colour = QColor(PROGRAMME_COLOURS[number % len(PROGRAMME_COLOURS)])
            for start, end in programme.ranges:
                left, right = view.x_of(start), view.x_of(end)
                if right < 0 or left > width:
                    continue
                box = QRectF(max(left, 0), 6, max(min(right, width) - max(left, 0), 2), 18)
                colour.setAlpha(230 if programme.name == self.selected else 140)
                painter.fillRect(box, colour)
                painter.setPen(QColor("#101114"))
                painter.drawText(
                    box.adjusted(4, 0, -2, 0), Qt.AlignmentFlag.AlignVCenter, programme.title or programme.name
                )
            painter.setPen(QPen(QColor("#e0e0e0"), 1, Qt.PenStyle.DotLine))
            for chapter in programme.chapters:
                x = int(view.x_of(chapter.frame))
                painter.drawLine(x, 6, x, 24)
        painter.setPen(QPen(QColor("#ffd54f"), 1))
        for bookmark in self.editor.document.bookmarks:
            x = int(view.x_of(bookmark.frame))
            painter.drawLine(x, 26, x, height)
            painter.drawText(x + 3, height - 4, bookmark.title)
        for mark, label in zip(self.marks, ("in", "out"), strict=True):
            if mark is not None:
                x = int(view.x_of(mark))
                painter.setPen(QPen(QColor("#80cbc4"), 2))
                painter.drawLine(x, 0, x, height)
                painter.drawText(x + 3, 40, label)
        painter.setPen(QPen(QColor("#ef5350"), 2))
        x = int(view.x_of(view.playhead))
        painter.drawLine(x, 0, x, height)


class EditTab(QWidget):
    """``get_root`` returns the library folder.  ``ask`` and ``ask_text`` are replaceable for tests."""

    def __init__(self, get_root: Callable[[], Path]):
        super().__init__()
        self.get_root = get_root
        self.recording_active: Callable[[], bool] = lambda: False  # Set by the window: is a tape being recorded?
        self.session: Path | None = None
        self.info: MasterInfo | None = None
        self.index: FrameIndex | None = None
        self.editor: Editor | None = None
        self.mark_in: int | None = None
        self.mark_out: int | None = None
        self.exporting: threading.Event | None = None
        self.last_results: list[ExportResult] = []
        self.signals = Signals()
        self.grabber = FrameGrabber(self.signals)
        self.ask = lambda text: QMessageBox.question(self, "Capture", text) == QMessageBox.StandardButton.Yes
        self.ask_text = lambda title, label, value="": QInputDialog.getText(self, title, label, text=value)

        self.sessions = QComboBox()
        self.sessions.setAccessibleName("Recording to edit")
        self.sessions.activated.connect(lambda _: self.open_selected())
        rescan = QPushButton("Refresh list")
        rescan.clicked.connect(self.refresh)
        top = QHBoxLayout()
        top.addWidget(QLabel("Recording"))
        top.addWidget(self.sessions, 1)
        top.addWidget(rescan)

        self.picture = QLabel("No recording open")
        self.picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.picture.setMinimumSize(384, 288)
        self.picture.setStyleSheet("background:#0c0d10; border-radius:6px;")
        self.programmes = QListWidget()
        self.programmes.setAccessibleName("Programmes")
        self.programmes.currentItemChanged.connect(lambda *_: self.selection_changed())
        self.programmes.itemDoubleClicked.connect(lambda _: self.jump_to_programme())
        side = QVBoxLayout()
        side.addWidget(QLabel("Programmes on this tape"))
        side.addWidget(self.programmes, 1)
        row = QHBoxLayout()
        for text, tip, action in (
            ("Rename…", "Change the file name of the selected programme", self.rename_programme),
            ("Title…", "Set the title shown in players", self.title_programme),
            ("Remove", "Remove the selected programme (the recording is not affected)", self.remove_programme),
        ):
            row.addWidget(self.button(text, tip, action))
        side.addLayout(row)
        middle = QHBoxLayout()
        middle.addWidget(self.picture, 3)
        middle.addLayout(side, 2)

        self.timeline = TimelineWidget()
        self.timeline.seek.connect(self.seek)
        self.timecode = QLineEdit("00:00:00:00")
        self.timecode.setAccessibleName("Timecode")
        self.timecode.setFixedWidth(120)
        self.timecode.setToolTip("Hours:minutes:seconds:frames. Type a time and press Enter to go there.")
        self.timecode.returnPressed.connect(self.goto_timecode)
        self.position = QLabel("")
        transport = QHBoxLayout()
        for text, tip, action in (
            ("⏮ Marker", "Previous in point, out point, chapter or bookmark", lambda: self.jump_marker(-1)),
            ("−1 s", "Back one second (Shift+Left)", lambda: self.step_seconds(-1)),
            ("◀ Frame", "Back one frame (Left)", lambda: self.step(-1)),
            ("Frame ▶", "Forward one frame (Right)", lambda: self.step(1)),
            ("+1 s", "Forward one second (Shift+Right)", lambda: self.step_seconds(1)),
            ("Marker ⏭", "Next in point, out point, chapter or bookmark", lambda: self.jump_marker(1)),
        ):
            transport.addWidget(self.button(text, tip, action))
        transport.addWidget(self.timecode)
        transport.addWidget(self.position, 1)
        for text, tip, action in (
            ("Zoom in", "Show less of the tape in more detail", lambda: self.zoom(2)),
            ("Zoom out", "Show more of the tape", lambda: self.zoom(0.5)),
            ("Whole tape", "Show the whole tape", self.zoom_fit),
        ):
            transport.addWidget(self.button(text, tip, action))

        marks = QHBoxLayout()
        for text, tip, action in (
            ("Mark in (I)", "The programme starts on this frame", self.set_mark_in),
            ("Mark out (O)", "The programme ends on this frame", self.set_mark_out),
            ("Add programme", "Make a programme from the marked in and out points", self.add_programme),
            ("Set start", "Move the selected programme's start to this frame", self.set_in),
            ("Set end", "Move the selected programme's end to this frame", self.set_out),
            ("Split here", "Split the selected programme in two at this frame", self.split_here),
            ("Cut out marked", "Remove the marked section from inside the selected programme", self.cut_out),
            ("Bookmark (B)", "Remember this frame", self.add_bookmark),
            ("Chapter", "Start a chapter of the selected programme here", self.add_chapter),
            ("Split tape at bookmarks", "Make one programme between each pair of bookmarks", self.split_at_bookmarks),
        ):
            marks.addWidget(self.button(text, tip, action))

        self.undo_button = self.button("Undo", "Undo the last edit (Ctrl+Z)", self.undo)
        self.redo_button = self.button("Redo", "Redo (Ctrl+Shift+Z)", self.redo)
        self.save_button = self.button("Save edits", "Save the edit lists beside the recording (Ctrl+S)", self.save)
        self.export_one = self.button(
            "Export selected", "Lossless copy of the selected programme", self.export_selected
        )
        self.export_all = self.button("Export all", "Lossless copies of every programme", self.export_everything)
        self.cancel_button = self.button("Cancel export", "Stop exporting", self.cancel_export)
        self.cancel_button.setVisible(False)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setVisible(False)
        bottom = QHBoxLayout()
        for widget in (self.undo_button, self.redo_button, self.save_button):
            bottom.addWidget(widget)
        bottom.addStretch()
        for widget in (self.progress, self.cancel_button, self.export_one, self.export_all):
            bottom.addWidget(widget)
        self.status = QLabel("Edits never change the recording. Exports are checked against it frame by frame.")
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addLayout(middle, 1)
        layout.addWidget(self.timeline)
        layout.addLayout(transport)
        layout.addLayout(marks)
        layout.addLayout(bottom)
        layout.addWidget(self.status)

        for keys, action in (
            ("Left", lambda: self.step(-1)),
            ("Right", lambda: self.step(1)),
            ("Shift+Left", lambda: self.step_seconds(-1)),
            ("Shift+Right", lambda: self.step_seconds(1)),
            ("I", self.set_mark_in),
            ("O", self.set_mark_out),
            ("B", self.add_bookmark),
            (QKeySequence.StandardKey.Undo, self.undo),
            (QKeySequence.StandardKey.Redo, self.redo),
            (QKeySequence.StandardKey.Save, self.save),
        ):
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(action)

        self.signals.loaded.connect(self.loaded)
        self.signals.waveform.connect(self.waveform_ready)
        self.signals.failed.connect(self.load_failed)
        self.signals.frame.connect(self.show_frame)
        self.signals.export_progress.connect(self.show_export_progress)
        self.signals.exported.connect(self.export_finished)
        self.refresh()
        self.update_controls()

    def button(self, text: str, tip: str, action) -> QPushButton:
        button = QPushButton(text)
        button.setToolTip(tip)
        button.clicked.connect(lambda: action())
        return button

    # -------------------------------------------------------------- sessions
    def refresh(self) -> None:
        current = self.sessions.currentData()
        self.sessions.clear()
        self.sessions.addItem("Choose a recording…", None)
        root = Path(self.get_root())
        if root.is_dir():
            for folder in sorted(p for p in root.iterdir() if p.is_dir() and SessionPaths(p).master.exists()):
                self.sessions.addItem(folder.name, str(folder))
        position = self.sessions.findData(current)
        self.sessions.setCurrentIndex(max(position, 0))

    def open_selected(self) -> None:
        path = self.sessions.currentData()
        if path and Path(path) != self.session:
            self.open_session(Path(path))

    def open_session(self, session: Path) -> bool:
        """Open a recording for editing.  Returns False when the person keeps unsaved edits."""
        if self.exporting is not None:
            self.say("Wait for the export to finish, or cancel it, before opening another recording.")
            return False
        if (
            self.editor is not None
            and self.editor.dirty
            and not self.ask("Discard the unsaved edits to this recording?")
        ):
            self.sessions.setCurrentIndex(max(self.sessions.findData(str(self.session)), 0))
            return False
        self.session, self.info, self.index, self.editor = session, None, None, None
        self.mark_in = self.mark_out = None
        self.timeline.set_recording(None, None)
        self.programmes.clear()
        self.picture.setPixmap(QPixmap())
        self.picture.setText("Reading the recording…")
        self.say(
            "Reading the recording. The first time, a long tape can take a few minutes to index."
            + (
                " A tape is being recorded: this runs at low priority and may take longer."
                if self.recording_active()
                else ""
            )
        )
        if self.sessions.findData(str(session)) < 0:
            self.sessions.addItem(session.name, str(session))
        self.sessions.setCurrentIndex(self.sessions.findData(str(session)))
        self.update_controls()
        threading.Thread(target=self.load, args=(session,), name="edit-load", daemon=True).start()
        return True

    def load(self, session: Path) -> None:
        try:
            info = probe_master(SessionPaths(session).master)
            index = load_frame_index(session, info)
        except (MasterError, OSError) as error:
            self.signals.failed.emit(str(session), str(error))
            return
        self.signals.loaded.emit(str(session), info, index)
        try:
            self.signals.waveform.emit(str(session), build_waveform(session, info))
        except (MasterError, OSError) as error:
            log.warning("No waveform for %s: %s", session.name, error)

    def loaded(self, session: str, info: MasterInfo, index: FrameIndex) -> None:
        if self.session is None or session != str(self.session):
            return
        self.info, self.index = info, index
        self.editor = Editor.open(self.session, str(info.frame_rate), index.count)
        self.timeline.set_recording(self.editor, index)
        self.rebuild_list()
        notes = list(self.editor.load_problems)
        gaps = len(index.irregular_frames())
        if gaps:
            notes.append(f"{gaps} place(s) where the recording's timing is irregular; cuts follow the real timing.")
        self.say(" ".join(notes) if notes else f"{index.count} frames. Edits never change the recording.")
        self.seek(0)
        self.update_controls()

    def waveform_ready(self, session: str, wave: Waveform) -> None:
        if self.session is not None and session == str(self.session):
            self.timeline.wave = wave
            self.timeline.update()

    def load_failed(self, session: str, message: str) -> None:
        if self.session is not None and session == str(self.session):
            self.picture.setText("This recording could not be opened")
            self.say(message, error=True)

    # ------------------------------------------------------------ navigation
    @property
    def playhead(self) -> int:
        return self.timeline.view.playhead

    def seek(self, frame: int) -> None:
        if not self.index or not self.info or not self.session:
            return
        frame = self.timeline.view.seek(frame)
        rate = self.info.frame_rate
        self.timecode.setText(frame_to_timecode(frame, rate))
        self.position.setText(f"frame {frame} of {self.index.count}")
        self.grabber.request(self.session, frame, self.index.time_of(frame), self.info)
        self.timeline.update()

    def step(self, frames: int) -> None:
        self.seek(self.playhead + frames)

    def step_seconds(self, seconds: int) -> None:
        if self.info:
            self.seek(self.playhead + round(seconds * self.info.frame_rate))

    def jump_marker(self, direction: int) -> None:
        if self.editor:
            markers = self.editor.markers()
            target = next_marker(self.playhead, markers) if direction > 0 else previous_marker(self.playhead, markers)
            if target is not None:
                self.seek(min(target, (self.index.count if self.index else 1) - 1))

    def goto_timecode(self) -> None:
        if not self.info:
            return
        try:
            self.seek(timecode_to_frame(self.timecode.text(), self.info.frame_rate))
        except ValueError as error:
            self.say(str(error), error=True)

    def zoom(self, factor: float) -> None:
        self.timeline.view.zoom(factor)
        self.timeline.update()

    def zoom_fit(self) -> None:
        self.timeline.view.zoom_to_fit()
        self.timeline.update()

    def show_frame(self, session: str, frame: int, image: QImage) -> None:
        if self.session is not None and session == str(self.session):
            pixmap = QPixmap.fromImage(image).scaled(
                self.picture.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            self.picture.setPixmap(pixmap)

    # --------------------------------------------------------------- editing
    def selected(self) -> str | None:
        item = self.programmes.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def edit(self, action: Callable[[], object], select: str | None = None) -> bool:
        """Run one edit, show any refusal in plain words, and refresh the view."""
        if self.editor is None:
            return False
        try:
            result = action()
        except EditError as error:
            self.say(str(error), error=True)
            return False
        name = select or getattr(result, "name", None) or self.selected()
        self.rebuild_list(name)
        self.say("Unsaved edits." if self.editor.dirty else "Edits saved.")
        return True

    def set_mark_in(self) -> None:
        self.mark_in = self.playhead
        self.refresh_marks()

    def set_mark_out(self) -> None:
        self.mark_out = self.playhead + 1  # the marked frame is the last one kept
        self.refresh_marks()

    def refresh_marks(self) -> None:
        self.timeline.marks = (self.mark_in, self.mark_out)
        self.timeline.update()
        self.update_controls()

    def marked(self) -> tuple[int, int] | None:
        if self.mark_in is None or self.mark_out is None:
            self.say("Mark an in point and an out point first.", error=True)
            return None
        return self.mark_in, self.mark_out

    def add_programme(self) -> None:
        marks = self.marked()
        if marks and self.edit(lambda: self.editor.add_programme(*marks)):
            self.mark_in = self.mark_out = None
            self.refresh_marks()

    def set_in(self) -> None:
        if name := self.selected():
            self.edit(lambda: self.editor.set_in(name, self.playhead))

    def set_out(self) -> None:
        if name := self.selected():
            self.edit(lambda: self.editor.set_out(name, self.playhead + 1))

    def split_here(self) -> None:
        name = self.selected()
        if name is None and self.editor:
            name = next((p.name for p in self.editor.document.programmes if p.contains(self.playhead)), None)
        if name:
            self.edit(lambda: self.editor.split_programme(name, self.playhead))
        else:
            self.say("Move to a frame inside a programme to split it.", error=True)

    def cut_out(self) -> None:
        name, marks = self.selected(), self.marked()
        if name and marks and self.edit(lambda: self.editor.cut_out(name, *marks)):
            self.mark_in = self.mark_out = None
            self.refresh_marks()

    def add_bookmark(self) -> None:
        if self.editor is None:
            return
        title, accepted = self.ask_text("Bookmark", "Note for this frame (optional):")
        if accepted:
            self.edit(lambda: self.editor.add_bookmark(self.playhead, title.strip()))

    def add_chapter(self) -> None:
        name = self.selected()
        if not name:
            self.say("Select the programme the chapter belongs to.", error=True)
            return
        title, accepted = self.ask_text("Chapter", "Chapter title:")
        if accepted:
            self.edit(lambda: self.editor.add_chapter(name, self.playhead, title.strip()))

    def split_at_bookmarks(self) -> None:
        if self.editor is None:
            return
        cuts = [b.frame for b in self.editor.document.bookmarks if b.frame > 0]
        if not cuts:
            self.say("Add a bookmark where each programme starts, then split.", error=True)
            return
        self.edit(lambda: self.editor.split_tape(cuts))

    def rename_programme(self) -> None:
        if name := self.selected():
            new_name, accepted = self.ask_text("Rename programme", "File name (letters, digits, dashes):", name)
            if accepted and new_name.strip():
                self.edit(lambda: self.editor.rename_programme(name, new_name.strip()), select=new_name.strip())

    def title_programme(self) -> None:
        if (name := self.selected()) and self.editor:
            title, accepted = self.ask_text("Programme title", "Title:", self.editor.document.programme(name).title)
            if accepted:
                self.edit(lambda: self.editor.set_title(name, title.strip()))

    def remove_programme(self) -> None:
        if name := self.selected():
            self.edit(lambda: self.editor.remove_programme(name))

    def undo(self) -> None:
        if self.editor and self.editor.can_undo():
            self.edit(self.editor.undo)

    def redo(self) -> None:
        if self.editor and self.editor.can_redo():
            self.edit(self.editor.redo)

    def save(self) -> bool:
        if self.editor is None:
            return False
        try:
            self.editor.save()
        except (EditError, OSError) as error:
            self.say(f"The edits could not be saved: {error}", error=True)
            return False
        self.say("Edits saved beside the recording. The recording itself is unchanged.")
        self.update_controls()
        return True

    def jump_to_programme(self) -> None:
        if (name := self.selected()) and self.editor:
            programme = self.editor.document.programme(name)
            if programme.ranges:
                self.timeline.view.zoom_to_range(programme.ranges[0][0], programme.ranges[-1][1])
                self.seek(programme.ranges[0][0])

    def selection_changed(self) -> None:
        self.timeline.selected = self.selected()
        self.timeline.update()
        self.update_controls()

    def rebuild_list(self, select: str | None = None) -> None:
        select = select or self.selected()
        self.programmes.blockSignals(True)
        self.programmes.clear()
        if self.editor and self.info:
            rate = self.info.frame_rate
            for programme in self.editor.document.programmes:
                length = frame_to_timecode(programme.frames, rate)
                start = frame_to_timecode(programme.first_frame or 0, rate)
                parts = f", {len(programme.ranges)} parts" if len(programme.ranges) > 1 else ""
                chapters = f", {len(programme.chapters)} chapters" if programme.chapters else ""
                detail = f"{programme.name}  ·  from {start}  ·  {length}{parts}{chapters}"
                label = f"{programme.title or programme.name}\n{detail}"
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, programme.name)
                self.programmes.addItem(item)
                if programme.name == select:
                    self.programmes.setCurrentItem(item)
        self.programmes.blockSignals(False)
        self.selection_changed()

    # ---------------------------------------------------------------- export
    def export_selected(self) -> None:
        if name := self.selected():
            self.start_export([name])

    def export_everything(self) -> None:
        if self.editor:
            self.start_export(self.editor.document.names())

    def start_export(self, names: list[str]) -> None:
        if not self.editor or not self.session or self.exporting is not None or not names:
            return
        if self.recording_active() and not self.ask(
            "A tape is being recorded right now. An export reads and writes a lot on the same disk, which can "
            "disturb the recording.\n\nIt is safer to export after the recording has finished. Export anyway?"
        ):
            return
        if self.editor.dirty and not self.save():
            return
        existing = [n for n in names if (SessionPaths(self.session).derivatives_dir / f"{n}.mkv").exists()]
        if existing:
            self.say(
                f"Already exported: {', '.join(existing)}. Exports are never overwritten; rename the programme "
                "to export it again.",
                error=True,
            )
            names = [n for n in names if n not in existing]
            if not names:
                return
        self.exporting = threading.Event()
        self.progress.setValue(0)
        self.update_controls()
        session, cancel = self.session, self.exporting
        total = len(names)

        def run() -> None:
            done = {name: 0.0 for name in names}

            def progress(name: str, fraction: float) -> None:
                done[name] = fraction
                self.signals.export_progress.emit(name, sum(done.values()) / total)

            try:
                results = export_batch(session, names, progress=progress, cancel=cancel)
            except Exception as error:  # the window must always get an answer
                log.exception("Export failed")
                results = [ExportResult(name=", ".join(names), errors=[str(error)])]
            self.signals.exported.emit(str(session), results)

        threading.Thread(target=run, name="edit-export", daemon=True).start()

    def cancel_export(self) -> None:
        if self.exporting is not None:
            self.exporting.set()
            self.say("Cancelling the export…")

    def show_export_progress(self, name: str, fraction: float) -> None:
        self.progress.setValue(int(fraction * 1000))
        self.say(f"Exporting and checking {name}…")

    def export_finished(self, session: str, results: list[ExportResult]) -> None:
        self.exporting = None
        self.last_results = results
        good = [r for r in results if r.ok]
        bad = [r for r in results if not r.ok and not r.cancelled]
        lines = []
        if good:
            lines.append(
                f"Exported and verified {len(good)} programme(s) into the recording's derivatives folder: "
                + ", ".join(r.output.name for r in good if r.output)
                + "."
            )
        lines += [f"{r.name} was not exported: {' '.join(r.errors)}" for r in bad]
        if any(r.cancelled for r in results):
            lines.append("Export cancelled; unfinished files were removed.")
        self.say(" ".join(lines) or "Nothing was exported.", error=bool(bad))
        self.update_controls()

    # ------------------------------------------------------------------ misc
    def say(self, text: str, error: bool = False) -> None:
        self.status.setStyleSheet("color:#ef5350;" if error else "")
        self.status.setText(text)

    def update_controls(self) -> None:
        ready = self.editor is not None and self.exporting is None
        has_programmes = bool(self.editor and self.editor.document.programmes)
        self.undo_button.setEnabled(bool(ready and self.editor.can_undo()))
        self.redo_button.setEnabled(bool(ready and self.editor.can_redo()))
        self.save_button.setEnabled(bool(ready and self.editor.dirty))
        self.export_one.setEnabled(bool(ready and self.selected()))
        self.export_all.setEnabled(bool(ready and has_programmes))
        self.cancel_button.setVisible(self.exporting is not None)
        self.progress.setVisible(self.exporting is not None)

    def busy(self) -> bool:
        return self.exporting is not None

    def has_unsaved_edits(self) -> bool:
        return bool(self.editor and self.editor.dirty)

    def shutdown(self) -> None:
        self.cancel_export()
        self.grabber.close()
