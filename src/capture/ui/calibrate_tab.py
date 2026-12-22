"""The Calibrate tab: field order, audio sync, the quality timeline and device profiles.

Everything here reads recordings and writes only small evidence, override and bookmark
files beside a session. Nothing writes to a master. Long work (decoding, scanning) runs
off the window's thread so the Record tab stays responsive.
"""

from __future__ import annotations

import logging
import queue
import subprocess
import threading
from collections import deque
from pathlib import Path

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSlider,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..calibration import field_order, profiles
from ..calibration import session as calibration
from ..events import Timeline, timecode

log = logging.getLogger("capture.calibration")

PANEL = (360, 288)  # One side of the field-order comparison.
STILL = (360, 288)  # Still frames in the sync and timeline views.
SEVERITY_COLOURS = {"info": "#9a9ca3", "warning": "#ffa726", "severe": "#ef5350"}
BOOKMARK_COLOUR = "#42a5f5"
SPEEDS = [("Normal speed", 1.0), ("Half speed", 2.0), ("Quarter speed", 4.0), ("One tenth speed", 10.0)]
ORDER_NAMES = {"tff": "Top field first (TFF)", "bff": "Bottom field first (BFF)", "unknown": "Unknown"}


class Worker(QThread):
    """Run one function off the window's thread and report its result or its error."""

    finished_with = Signal(object)
    failed = Signal(str)
    progressed = Signal(str)

    def __init__(self, function, parent=None):
        super().__init__(parent)
        self.function = function

    def run(self):
        try:
            self.finished_with.emit(self.function(self))
        except Exception as error:  # noqa: BLE001 - shown to the person, and logged.
            log.exception("Calibration task failed")
            self.failed.emit(str(error) or error.__class__.__name__)


class Tasks(QObject):
    """Keeps workers alive while they run and stops accepting results after shutdown."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.running: set[Worker] = set()

    def start(self, function, done, failed, progress=None) -> Worker:
        worker = Worker(function, self)
        worker.finished_with.connect(done)
        worker.failed.connect(failed)
        if progress:
            worker.progressed.connect(progress)
        worker.finished.connect(lambda: self.running.discard(worker))
        self.running.add(worker)
        worker.start()
        return worker

    def busy(self) -> bool:
        return any(worker.isRunning() for worker in self.running)

    def shutdown(self):
        for worker in list(self.running):
            worker.blockSignals(True)
            worker.wait(15000)
        self.running.clear()


def picture(data: bytes, width: int, height: int) -> QPixmap:
    return QPixmap.fromImage(QImage(data, width, height, width * 3, QImage.Format.Format_RGB888).copy())


def heading(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color: #9a9ca3;")
    return label


# ---------------------------------------------------------------- field-order preview


class ComparisonPlayer(QWidget):
    """Plays a passage as TFF (left) and BFF (right), one picture per field.

    A reader thread decodes into a small queue; a timer shows pictures at the chosen speed.
    Recent pictures are kept so stepping backwards works while paused.
    """

    HISTORY = 100

    def __init__(self):
        super().__init__()
        self.view = QLabel("Choose a recording to compare field orders")
        self.view.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.view.setMinimumSize(PANEL[0] * 2, PANEL[1])
        self.view.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.view.setStyleSheet("background: #000; color: #777; border-radius: 10px;")
        labels = QHBoxLayout()
        for text in ("Shown as top field first (TFF)", "Shown as bottom field first (BFF)"):
            label = QLabel(text)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            labels.addWidget(label)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(labels)
        layout.addWidget(self.view, 1)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.advance)
        self.frames: queue.Queue = queue.Queue(maxsize=12)
        self.history: deque[bytes] = deque(maxlen=self.HISTORY)
        self.cursor = -1  # Index into history of the picture on screen.
        self.process = None
        self.reader = None
        self.stop = threading.Event()
        self.path = None
        self.start = 0.0
        self.seconds = 10.0
        self.slow = 1.0
        self.field_rate = 50.0
        self.playing = False
        self.shown = 0

    def load(self, path, start=0.0, seconds=10.0, field_rate=50.0):
        self.close_stream()
        self.path, self.start, self.seconds, self.field_rate = path, start, seconds, field_rate
        self.history.clear()
        self.cursor = -1
        self.open_stream()

    def open_stream(self):
        if self.path is None:
            return
        command = field_order.comparison_command(
            self.path, self.start, self.seconds, size=(PANEL[0] * 2, PANEL[1]), panel_width=PANEL[0]
        )
        try:
            self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as error:
            self.view.setText(f"The preview could not start: {error}")
            return
        self.frames = queue.Queue(maxsize=12)
        self.stop = threading.Event()
        self.reader = threading.Thread(
            target=self.read, args=(self.process, self.frames, self.stop), name="field-order-preview", daemon=True
        )
        self.reader.start()

    @staticmethod
    def read(process, frames, stop):
        size = PANEL[0] * 2 * PANEL[1] * 3
        while not stop.is_set():
            data = process.stdout.read(size)
            if len(data) < size:
                data = None  # End of the passage.
            while not stop.is_set():
                try:
                    frames.put(data, timeout=0.1)
                    break
                except queue.Full:
                    continue
            if data is None:
                return

    def close_stream(self):
        process, self.process = self.process, None
        if process is not None:
            self.stop.set()
            process.kill()
            if self.reader is not None:
                self.reader.join(timeout=5)
            process.stdout.close()
            process.wait()
        self.reader = None

    def set_speed(self, slow):
        self.slow = slow
        if self.playing:
            self.timer.start(max(1, round(1000 * self.slow / self.field_rate)))

    def play(self):
        if self.path is None:
            return
        self.playing = True
        self.timer.start(max(1, round(1000 * self.slow / self.field_rate)))

    def pause(self):
        self.playing = False
        self.timer.stop()

    def advance(self) -> bool:
        """Show the next picture. Returns False when none is ready yet."""
        if self.cursor < len(self.history) - 1:
            self.cursor += 1
            self.draw()
            return True
        try:
            data = self.frames.get_nowait()
        except queue.Empty:
            return False
        if data is None:  # Loop the passage.
            self.close_stream()
            self.open_stream()
            return False
        if len(self.history) == self.history.maxlen:
            self.cursor -= 1
        self.history.append(data)
        self.cursor = len(self.history) - 1
        self.shown += 1
        self.draw()
        return True

    def step(self, fields: int):
        """Step by fields while paused; two fields make a frame. Negative steps go back."""
        self.pause()
        if fields < 0:
            self.cursor = max(0, self.cursor + fields)
            self.draw()
            return
        for _ in range(fields):
            for _ in range(200):  # Give the decoder up to two seconds for a picture.
                if self.advance():
                    break
                if self.process is None:
                    return
                QThread.msleep(10)

    def draw(self):
        if 0 <= self.cursor < len(self.history):
            image = picture(self.history[self.cursor], PANEL[0] * 2, PANEL[1])
            self.view.setPixmap(
                image.scaled(
                    self.view.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation
                )
            )

    def shutdown(self):
        self.pause()
        self.close_stream()


# ---------------------------------------------------------------- drawing widgets


class WaveformView(QWidget):
    """A stretch of audio. Click to place the audio cue; the video cue is drawn for comparison."""

    cue_picked = Signal(float)

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(110)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.peaks = None
        self.start = 0.0
        self.seconds = 1.0
        self.audio_cue = None
        self.video_cue = None

    def show_audio(self, peaks, start, seconds):
        self.peaks, self.start, self.seconds = peaks, start, max(seconds, 1e-6)
        self.update()

    def set_cues(self, video=None, audio=None):
        self.video_cue, self.audio_cue = video, audio
        self.update()

    def position(self, time):
        return (time - self.start) / self.seconds * self.width()

    def mousePressEvent(self, event):
        if self.peaks is not None and event.button() == Qt.MouseButton.LeftButton:
            self.pick(self.start + event.position().x() / max(1, self.width()) * self.seconds)

    def pick(self, time):
        self.audio_cue = min(max(time, self.start), self.start + self.seconds)
        self.update()
        self.cue_picked.emit(self.audio_cue)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#202226"))
        middle = self.height() / 2
        if self.peaks is None:
            painter.setPen(QColor("#777"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Load a position to see its sound")
            return
        # Cue lines first, so a sound only a pixel wide still shows on top of its own marker.
        for cue, colour, name in ((self.video_cue, "#ffa726", "picture"), (self.audio_cue, "#42a5f5", "sound")):
            if cue is not None and self.start <= cue <= self.start + self.seconds:
                painter.setPen(QPen(QColor(colour), 1))
                x = self.position(cue)
                painter.drawLine(QPointF(x, 0), QPointF(x, self.height()))
                painter.drawText(QPointF(min(x + 4, self.width() - 50), 12 if name == "picture" else 26), name)
        painter.setPen(QColor("#66bb6a"))
        count = len(self.peaks)
        width = max(1, self.width())
        for column in range(width):
            # Every bucket under a column counts, so a click a few samples long is never skipped.
            first = column * count // width
            last = max(first + 1, (column + 1) * count // width)
            low = float(self.peaks[first:last, 0].min())
            high = float(self.peaks[first:last, 1].max())
            painter.drawLine(QPointF(column, middle - high * middle), QPointF(column, middle - low * middle + 1))


class TimelineBar(QWidget):
    """The whole recording as a bar with a marker for every event. Click to jump."""

    picked = Signal(float)

    def __init__(self):
        super().__init__()
        self.setFixedHeight(46)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.duration = 0.0
        self.events = []
        self.cursor = None

    def show_events(self, events, duration):
        self.events = list(events)
        self.duration = max(duration or 0.0, max((event.end or event.start for event in self.events), default=0.0))
        self.update()

    def set_cursor(self, time):
        self.cursor = time
        self.update()

    def mousePressEvent(self, event):
        if self.duration > 0 and event.button() == Qt.MouseButton.LeftButton:
            self.picked.emit(event.position().x() / max(1, self.width()) * self.duration)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        track = QRectF(0, 14, self.width(), 18)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#2a2c31"))
        painter.drawRoundedRect(track, 4, 4)
        if self.duration <= 0:
            return
        scale = self.width() / self.duration
        for item in self.events:
            colour = QColor(BOOKMARK_COLOUR if item.kind == "bookmark" else SEVERITY_COLOURS[item.severity])
            left = item.start * scale
            width = max(3.0, ((item.end if item.end is not None else self.duration) - item.start) * scale)
            painter.setBrush(colour)
            if item.kind == "bookmark":
                painter.drawRect(QRectF(left - 1, 6, 2, 34))
            else:
                painter.drawRect(QRectF(left, 14, width, 18))
        if self.cursor is not None:
            painter.setPen(QPen(QColor("#ffffff"), 1))
            x = self.cursor * scale
            painter.drawLine(QPointF(x, 2), QPointF(x, self.height() - 2))


class StillView(QLabel):
    def __init__(self, text="No picture"):
        super().__init__(text)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFixedSize(*STILL)
        self.setStyleSheet("background: #000; color: #777; border-radius: 8px;")

    def show_rgb(self, data):
        if data:
            self.setPixmap(picture(data, *STILL))
        else:
            self.setText("No picture")


# ---------------------------------------------------------------- the panels


class Panel(QWidget):
    """Shared plumbing: the current recording and background tasks."""

    def __init__(self, tab):
        super().__init__()
        self.tab = tab
        self.tasks = tab.tasks

    @property
    def recording(self) -> Path | None:
        return self.tab.recording

    @property
    def session(self) -> Path | None:
        return self.tab.session_folder

    def set_recording(self):
        """Called when the tab's recording changes."""

    def shutdown(self):
        pass

    def media_info(self):
        from ..calibration import media

        if self.tab.info is None and self.recording is not None:
            self.tab.info = media.probe(self.recording)
        return self.tab.info


class FieldOrderPanel(Panel):
    def __init__(self, tab):
        super().__init__(tab)
        self.player = ComparisonPlayer()
        self.position = QSlider(Qt.Orientation.Horizontal)
        self.position.setToolTip("Where in the recording the comparison passage starts")
        self.position.sliderReleased.connect(self.reload)
        self.position_label = QLabel("0:00:00")
        self.speed = QComboBox()
        for label, value in SPEEDS:
            self.speed.addItem(label, value)
        self.speed.currentIndexChanged.connect(lambda: self.player.set_speed(self.speed.currentData()))
        self.play = QPushButton("Play")
        self.play.clicked.connect(self.toggle)
        controls = QHBoxLayout()
        controls.addWidget(self.play)
        for text, fields, tip in (
            ("◀ Frame", -2, "Back one frame (two fields)"),
            ("◀ Field", -1, "Back one field"),
            ("Field ▶", 1, "Forward one field"),
            ("Frame ▶", 2, "Forward one frame (two fields)"),
        ):
            button = QPushButton(text)
            button.setToolTip(tip)
            button.clicked.connect(lambda _=False, count=fields: self.step(count))
            controls.addWidget(button)
        controls.addWidget(self.speed)
        controls.addWidget(self.position, 1)
        controls.addWidget(self.position_label)

        self.analyse = QPushButton("Measure field order")
        self.analyse.setObjectName("primary")
        self.analyse.clicked.connect(self.measure)
        self.measured = heading("Not measured yet.")
        self.decision = QLabel("Field order: unknown")
        self.decision.setWordWrap(True)
        self.choice = QComboBox()
        self.choice.addItem("Automatic (use the measurement)", None)
        self.choice.addItem("Top field first (TFF)", "tff")
        self.choice.addItem("Bottom field first (BFF)", "bff")
        self.choice.setToolTip("Applies to this tape only. The master is not changed.")
        self.choice.activated.connect(self.override)
        form = QFormLayout()
        form.addRow("For this tape", self.choice)
        side = QGroupBox("Field order")
        box = QVBoxLayout(side)
        box.addWidget(heading("The correct side moves smoothly. The wrong side judders back and forth."))
        box.addWidget(self.analyse)
        box.addWidget(self.measured)
        box.addWidget(self.decision)
        box.addLayout(form)
        box.addStretch()
        side.setFixedWidth(330)

        left = QVBoxLayout()
        left.addWidget(self.player, 1)
        left.addLayout(controls)
        layout = QHBoxLayout(self)
        layout.addLayout(left, 1)
        layout.addWidget(side)

    def set_recording(self):
        self.player.shutdown()
        self.play.setText("Play")
        self.measured.setText("Not measured yet.")
        if self.recording is None:
            self.decision.setText("Field order: unknown")
            return
        try:
            info = self.media_info()
        except Exception as error:  # noqa: BLE001
            self.measured.setText(str(error))
            return
        self.position.setRange(0, max(0, int(info.duration) - 2))
        self.position.setValue(0)
        self.player.load(self.recording, 0.0, min(10.0, info.duration), float(info.fps) * 2)
        self.player.step(1)
        evidence = profiles.latest_evidence(self.session, "field-order")
        if evidence:
            self.measured.setText(f"Last measurement: {evidence.get('reason', '')}")
        self.choice.setCurrentIndex(max(0, self.choice.findData(profiles.load_overrides(self.session).field_order)))
        self.show_decision()

    def show_decision(self):
        decision = calibration.field_order_for(self.session, self.tab.device_profile())
        review = "  ·  needs review" if decision.needs_review else ""
        self.decision.setText(f"<b>Field order: {ORDER_NAMES[decision.order]}</b>{review}<br>{decision.explanation}")
        return decision

    def reload(self):
        if self.recording is None:
            return
        was_playing = self.player.playing
        info = self.media_info()
        start = float(self.position.value())
        self.position_label.setText(timecode(start)[:-4])
        self.player.load(self.recording, start, min(10.0, max(1.0, info.duration - start)), float(info.fps) * 2)
        if was_playing:
            self.player.play()
        else:
            self.player.step(1)

    def toggle(self):
        if self.player.playing:
            self.player.pause()
        else:
            self.player.play()
        self.play.setText("Pause" if self.player.playing else "Play")

    def step(self, fields):
        self.player.step(fields)
        self.play.setText("Play")

    def measure(self):
        if self.recording is None:
            return
        self.analyse.setEnabled(False)
        self.measured.setText("Measuring…")
        recording, session = self.recording, self.session

        def work(worker):
            analysis = field_order.analyse_file(
                recording, progress=lambda done, total: worker.progressed.emit(f"Measuring… {done} of {total}")
            )
            profiles.save_evidence(session, "field-order", {**analysis.to_dict(), "recording": recording.name})
            return analysis

        self.tasks.start(work, self.measured_done, self.failed, self.measured.setText)

    def measured_done(self, analysis):
        self.analyse.setEnabled(True)
        confidence = f" (confidence: {analysis.confidence_label})" if analysis.conclusive else ""
        self.measured.setText(f"Measured: {ORDER_NAMES[analysis.order]}{confidence}. {analysis.reason}")
        self.show_decision()

    def failed(self, message):
        self.analyse.setEnabled(True)
        self.measured.setText(f"The measurement failed: {message}")

    def override(self):
        if self.session is not None:
            calibration.set_field_order(self.session, self.choice.currentData())
            self.show_decision()

    def shutdown(self):
        self.player.shutdown()


class SyncPanel(Panel):
    """Automatic flash-and-click measurement, hand-picked cue pairs, results and overrides."""

    def __init__(self, tab):
        super().__init__(tab)
        self.measurement = None
        self.frame = 0
        self.video_cue = None
        self.audio_cue = None
        self.still = StillView("Load a position")
        self.wave = WaveformView()
        self.wave.cue_picked.connect(self.audio_picked)
        self.at = QDoubleSpinBox()
        self.at.setDecimals(2)
        self.at.setSuffix(" s")
        self.at.setRange(0, 0)
        load = QPushButton("Go")
        load.clicked.connect(lambda: self.show_frame(round(self.at.value() * self.rate())))
        steps = QHBoxLayout()
        steps.addWidget(QLabel("Position"))
        steps.addWidget(self.at)
        steps.addWidget(load)
        for text, frames in (("◀ 1 s", -25), ("◀ Frame", -1), ("Frame ▶", 1), ("1 s ▶", 25)):
            button = QPushButton(text)
            button.clicked.connect(lambda _=False, count=frames: self.show_frame(self.frame + count))
            steps.addWidget(button)
        steps.addStretch()
        self.cues = heading(
            "Step to the frame where the flash or clap is first seen, then click the start of its sound below."
        )
        self.mark = QPushButton("This frame is the picture cue")
        self.mark.clicked.connect(self.video_picked)
        self.add = QPushButton("Add cue pair")
        self.add.setEnabled(False)
        self.add.clicked.connect(self.add_pair)
        marks = QHBoxLayout()
        marks.addWidget(self.mark)
        marks.addWidget(self.add)
        marks.addStretch()
        self.pairs = QListWidget()
        self.pairs.setMaximumHeight(96)
        remove = QPushButton("Remove pair")
        remove.clicked.connect(lambda: self.pairs.takeItem(self.pairs.currentRow()))
        self.from_pairs = QPushButton("Measure from these pairs")
        self.from_pairs.clicked.connect(self.measure_pairs)
        pair_buttons = QHBoxLayout()
        pair_buttons.addWidget(remove)
        pair_buttons.addWidget(self.from_pairs)
        pair_buttons.addStretch()
        manual = QGroupBox("Pick cues by hand")
        box = QVBoxLayout(manual)
        row = QHBoxLayout()
        row.addWidget(self.still)
        column = QVBoxLayout()
        column.addWidget(self.wave)
        column.addLayout(steps)
        column.addWidget(self.cues)
        column.addLayout(marks)
        row.addLayout(column, 1)
        box.addLayout(row)
        box.addWidget(self.pairs)
        box.addLayout(pair_buttons)

        self.auto = QPushButton("Measure automatically")
        self.auto.setObjectName("primary")
        self.auto.setToolTip("Finds flashes and clicks near the beginning, middle and end")
        self.auto.clicked.connect(lambda: self.measure_auto(False))
        self.whole = QPushButton("Measure the whole recording")
        self.whole.setToolTip("Slower. Also finds timing jumps between the sampled stretches.")
        self.whole.clicked.connect(lambda: self.measure_auto(True))
        self.result = QLabel("Not measured yet.")
        self.result.setWordWrap(True)
        self.result.setTextFormat(Qt.TextFormat.RichText)
        self.save = QPushButton("Save this result")
        self.save.setEnabled(False)
        self.save.setToolTip("Stores the measurement as evidence and sets this tape's sync state")
        self.save.clicked.connect(self.save_result)
        self.offset = QDoubleSpinBox()
        self.offset.setRange(-2000, 2000)
        self.offset.setDecimals(1)
        self.offset.setSuffix(" ms")
        self.offset.setSpecialValueText("No override")
        self.offset.setMinimum(-2000.1)
        self.offset.setValue(-2000.1)
        self.offset.setToolTip(
            "Measured error to undo in copies of this tape. Positive means late audio. The master is never changed."
        )
        apply = QPushButton("Apply")
        apply.setToolTip("Use this correction for copies made from this tape. The master is never changed.")
        apply.clicked.connect(self.apply_override)
        self.applied = heading("")
        results = QGroupBox("Audio sync")
        side = QVBoxLayout(results)
        side.addWidget(heading("Offset is sound time minus picture time. Positive means late audio."))
        side.addWidget(self.auto)
        side.addWidget(self.whole)
        self.result.setAlignment(Qt.AlignmentFlag.AlignTop)
        side.addWidget(self.result)
        side.addWidget(self.save)
        correction = QHBoxLayout()
        correction.addWidget(QLabel("Correction"))
        correction.addWidget(self.offset, 1)
        correction.addWidget(apply)
        side.addLayout(correction)
        side.addWidget(self.applied)
        side.addStretch()
        results.setFixedWidth(330)
        layout = QHBoxLayout(self)
        layout.addWidget(manual, 1)
        layout.addWidget(results)

    def rate(self):
        info = self.tab.info
        return float(info.fps) if info else 25.0

    def set_recording(self):
        self.measurement = None
        self.video_cue = self.audio_cue = None
        self.pairs.clear()
        self.save.setEnabled(False)
        self.result.setText("Not measured yet.")
        self.wave.show_audio(None, 0, 1)
        self.wave.peaks = None
        self.still.setText("Load a position")
        if self.recording is None:
            return
        try:
            info = self.media_info()
        except Exception as error:  # noqa: BLE001
            self.result.setText(str(error))
            return
        self.at.setRange(0, max(0.0, info.duration - 1 / self.rate()))
        evidence = profiles.latest_evidence(self.session, "audio-sync")
        if evidence:
            self.result.setText(f"Last saved measurement: {evidence.get('explanation', '')}")
        self.show_override()

    def show_override(self):
        overrides = profiles.load_overrides(self.session)
        self.offset.setValue(overrides.audio_offset_ms if overrides.audio_offset_ms is not None else -2000.1)
        try:
            correction = calibration.correction_for(self.session)
            self.applied.setText(correction.describe())
        except ImportError:
            self.applied.setText("")

    def show_frame(self, frame):
        if self.recording is None:
            return
        from ..calibration import media

        info = self.media_info()
        self.frame = max(0, min(int(frame), info.frame_count - 1))
        moment = self.frame / self.rate()
        self.at.setValue(moment)
        try:
            self.still.show_rgb(media.grab_frame(info, self.frame, *STILL))
            if info.has_audio:
                span = media.window(info, max(0.0, moment - 0.5), 1.0)
                origin, samples = media.read_audio(info, span)
                self.wave.show_audio(media.waveform(samples, 4000), origin, len(samples) / info.sample_rate)
        except media.MediaError as error:
            self.cues.setText(str(error))
        self.wave.set_cues(self.video_cue, self.audio_cue)

    def video_picked(self):
        self.video_cue = self.frame / self.rate()
        self.wave.set_cues(self.video_cue, self.audio_cue)
        self.describe_cues()

    def audio_picked(self, time):
        self.audio_cue = time
        self.describe_cues()

    def describe_cues(self):
        self.add.setEnabled(self.video_cue is not None and self.audio_cue is not None)
        if self.add.isEnabled():
            offset = (self.audio_cue - self.video_cue) * 1000
            self.cues.setText(
                f"Picture at {self.video_cue:.3f} s, sound at {self.audio_cue:.3f} s: audio is "
                f"{abs(offset):.0f} ms {'late' if offset > 0 else 'early'}."
            )
        elif self.video_cue is not None:
            self.cues.setText(f"Picture cue at {self.video_cue:.3f} s. Now click the start of its sound.")
        else:
            self.cues.setText(f"Sound cue at {self.audio_cue:.3f} s. Now mark the frame where it is first seen.")

    def add_pair(self):
        offset = (self.audio_cue - self.video_cue) * 1000
        item = QListWidgetItem(
            f"Picture {timecode(self.video_cue)}  ·  sound {timecode(self.audio_cue)}  ·  {offset:+.0f} ms"
        )
        item.setData(Qt.ItemDataRole.UserRole, (self.video_cue, self.audio_cue))
        self.pairs.addItem(item)
        self.video_cue = self.audio_cue = None
        self.wave.set_cues(None, None)
        self.add.setEnabled(False)

    def cue_pairs(self):
        return [self.pairs.item(row).data(Qt.ItemDataRole.UserRole) for row in range(self.pairs.count())]

    def measure_pairs(self):
        from ..calibration import audio_sync

        if self.recording is None or not self.cue_pairs():
            self.result.setText("Add at least one cue pair first.")
            return
        info = self.media_info()
        self.show_measurement(audio_sync.measure_manual(self.cue_pairs(), info.duration, None, 1000 / self.rate()))

    def measure_auto(self, whole):
        if self.recording is None:
            return
        self.auto.setEnabled(False)
        self.whole.setEnabled(False)
        self.result.setText("Measuring…")
        recording = self.recording
        order = calibration.field_order_for(self.session).order

        def work(worker):
            from ..calibration import audio_sync

            return audio_sync.measure_file(
                recording,
                windows=0 if whole else 3,
                field_order=order if order in ("tff", "bff") else None,
                progress=lambda done, total: worker.progressed.emit(f"Measuring… {done} of {total}"),
            )

        self.tasks.start(work, self.show_measurement, self.failed, self.result.setText)

    def failed(self, message):
        self.auto.setEnabled(True)
        self.whole.setEnabled(True)
        self.result.setText(f"The measurement failed: {message}")

    def show_measurement(self, measurement):
        self.auto.setEnabled(True)
        self.whole.setEnabled(True)
        self.measurement = measurement
        self.save.setEnabled(measurement.pair_count > 0)
        verdict = {
            "verified": "In sync",
            "correction_required": "Correction required",
            "unverified": "Not verified",
        }[measurement.verdict]
        lines = [f"<b>{verdict}</b> ({measurement.pair_count} cue pairs, confidence: {measurement.confidence_label})"]
        lines.append(measurement.explanation)
        if measurement.offset_ms is not None:
            lines.append(f"Offset at start: {measurement.offset_ms:+.1f} ms ± {measurement.offset_uncertainty_ms:.1f}")
        if measurement.drift_ppm is not None:
            lines.append(f"Drift: {measurement.drift_ppm:+.1f} ppm ({measurement.drift_ms_per_hour:+.0f} ms per hour)")
        for window in measurement.windows:
            lines.append(f"{window['window'].capitalize()}: {window['median_offset_ms']:+.1f} ms")
        self.result.setText("<br>".join(lines))

    def save_result(self):
        if self.measurement is not None and self.session is not None:
            calibration.record_sync(self.session, self.measurement, self.recording.name)
            self.save.setEnabled(False)
            self.show_override()
            self.tab.changed.emit()

    def apply_override(self):
        if self.session is None:
            return
        overrides = profiles.load_overrides(self.session)
        overrides.audio_offset_ms = None if self.offset.value() < -2000 else self.offset.value()
        profiles.save_overrides(self.session, overrides)
        self.show_override()


class TimelinePanel(Panel):
    def __init__(self, tab):
        super().__init__(tab)
        self.timeline = None
        self.bar = TimelineBar()
        self.bar.picked.connect(self.jump)
        self.list = QListWidget()
        self.list.currentItemChanged.connect(self.selected)
        self.filter = QComboBox()
        for label, value in (("All events", "info"), ("Warnings and severe", "warning"), ("Severe only", "severe")):
            self.filter.addItem(label, value)
        self.filter.currentIndexChanged.connect(self.refresh)
        self.summary = heading("")
        self.still = StillView("Select an event to see it")
        self.where = QLabel("")
        scan = QPushButton("Scan recording")
        scan.setToolTip("Looks through the finished master for blank picture, silence, clipping and timestamp gaps")
        scan.clicked.connect(self.scan)
        self.scan_button = scan
        bookmark = QPushButton("Bookmark here")
        bookmark.clicked.connect(self.add_bookmark)
        remove = QPushButton("Remove bookmark")
        remove.clicked.connect(self.remove_bookmark)
        export = QPushButton("Export report…")
        export.clicked.connect(lambda: self.export())
        previous = QPushButton("◀ Previous event")
        previous.clicked.connect(lambda: self.neighbour(-1))
        following = QPushButton("Next event ▶")
        following.clicked.connect(lambda: self.neighbour(1))
        top = QHBoxLayout()
        top.addWidget(self.filter)
        top.addWidget(self.summary, 1)
        top.addWidget(scan)
        top.addWidget(export)
        side = QVBoxLayout()
        side.addWidget(self.still)
        side.addWidget(self.where)
        row = QHBoxLayout()
        row.addWidget(previous)
        row.addWidget(following)
        side.addLayout(row)
        row = QHBoxLayout()
        row.addWidget(bookmark)
        row.addWidget(remove)
        side.addLayout(row)
        side.addStretch()
        body = QHBoxLayout()
        body.addWidget(self.list, 1)
        body.addLayout(side)
        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.bar)
        layout.addLayout(body, 1)
        self.time = 0.0

    def set_recording(self):
        self.time = 0.0
        self.still.setText("Select an event to see it")
        self.where.setText("")
        self.refresh()

    def refresh(self):
        self.list.clear()
        if self.session is None:
            self.timeline = None
            self.bar.show_events([], 0)
            self.summary.setText("")
            return
        duration = self.tab.info.duration if self.tab.info else None
        self.timeline = Timeline(self.session, duration)
        events = self.timeline.events(minimum_severity=self.filter.currentData())
        self.bar.show_events(events, duration)
        for event in events:
            until = "" if event.end in (None, event.start) else f" – {timecode(event.end)}"
            ongoing = " (ongoing)" if event.end is None else ""
            text = f"{timecode(event.start)}{until}{ongoing}  ·  {event.label}"
            if event.kind != "bookmark":
                text += f"  ·  {event.severity}, {event.certainty}"
            if event.message:
                text += f"\n{event.message}"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, event)
            item.setForeground(
                QColor(BOOKMARK_COLOUR if event.kind == "bookmark" else SEVERITY_COLOURS[event.severity])
                if event.severity != "info" or event.kind == "bookmark"
                else self.palette().text().color()
            )
            self.list.addItem(item)
        quality = self.timeline.summary()["signal_quality"].replace("_", " ")
        notes = [f"Signal quality: {quality}", f"{len(events)} shown"]
        if self.timeline.approximate:
            notes.append("live event times are approximate")
        notes += self.timeline.problems
        self.summary.setText("  ·  ".join(notes))

    def selected(self, item, _previous=None):
        if item is not None:
            event = item.data(Qt.ItemDataRole.UserRole)
            self.jump(event.start)

    def jump(self, time):
        """Show the picture at a time on the timeline."""
        self.time = max(0.0, float(time))
        self.bar.set_cursor(self.time)
        self.where.setText(f"Showing {timecode(self.time)}")
        if self.recording is None:
            return
        from ..calibration import media

        try:
            info = self.media_info()
            self.still.show_rgb(media.grab_frame(info, round(self.time * float(info.fps)), *STILL))
        except Exception as error:  # noqa: BLE001
            self.still.setText(str(error))

    def neighbour(self, direction):
        if self.timeline is None:
            return
        filters = {"minimum_severity": self.filter.currentData()}
        event = (
            self.timeline.next_event(self.time, **filters)
            if direction > 0
            else self.timeline.previous_event(self.time, **filters)
        )
        if event is None:
            return
        for row in range(self.list.count()):
            if self.list.item(row).data(Qt.ItemDataRole.UserRole).id == event.id:
                self.list.setCurrentRow(row)
                return

    def add_bookmark(self, note=None):
        if self.timeline is None:
            return
        if note is None or note is False:
            note, accepted = QInputDialog.getText(self, "Bookmark", f"Note for {timecode(self.time)}:")
            if not accepted:
                return
        self.timeline.add_bookmark(self.time, note)
        self.refresh()

    def remove_bookmark(self):
        item = self.list.currentItem()
        if item and self.timeline and item.data(Qt.ItemDataRole.UserRole).kind == "bookmark":
            self.timeline.remove_bookmark(item.data(Qt.ItemDataRole.UserRole).id)
            self.refresh()

    def scan(self):
        if self.session is None or self.recording is None:
            return
        self.scan_button.setEnabled(False)
        self.summary.setText("Scanning…")
        session, name = self.session, self.recording.name

        def work(worker):
            from ..calibration import scan

            last = {}

            def progress(stage, fraction):
                percent = int(fraction * 20) * 5
                if last.get(stage) != percent:
                    last[stage] = percent
                    worker.progressed.emit(f"Scanning {stage}: {percent}%")

            scan.scan_session(session, master=name, progress=progress)
            return calibration.record_signal_quality(session)

        self.tasks.start(work, self.scanned, self.scan_failed, self.summary.setText)

    def scanned(self, _quality):
        self.scan_button.setEnabled(True)
        self.refresh()
        self.tab.changed.emit()

    def scan_failed(self, message):
        self.scan_button.setEnabled(True)
        self.summary.setText(f"The scan failed: {message}")

    def export(self, destination=None):
        if self.timeline is None:
            return None
        if destination is None:
            destination, _ = QFileDialog.getSaveFileName(
                self,
                "Export event report",
                str(self.session / f"{self.session.name}-events.csv"),
                "CSV (*.csv);;Markdown (*.md);;JSON (*.json);;Text (*.txt)",
            )
            if not destination:
                return None
        try:
            return self.timeline.export(destination)
        except FileExistsError:
            QMessageBox.information(
                self, "Report not written", "A file with that name already exists. Choose another name."
            )
            return None


class ProfilePanel(Panel):
    """Device calibration profiles: what has been validated for each capture device and input."""

    def __init__(self, tab, folder=None):
        super().__init__(tab)
        self.store = profiles.ProfileStore(folder)
        self.list = QListWidget()
        self.list.currentItemChanged.connect(self.show_profile)
        self.detail = QLabel("No profile selected.")
        self.detail.setWordWrap(True)
        self.detail.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.detail.setTextFormat(Qt.TextFormat.RichText)
        self.status = heading("")
        buttons = QHBoxLayout()
        for text, action, tip in (
            ("Save this tape's calibration…", self.save_from_tape, "Create or update a device profile from this tape"),
            ("Use for this device", self.use, "Use this profile's field order when a tape gives no verdict"),
            ("Import…", self.import_profile, ""),
            ("Export…", self.export_profile, ""),
            ("Delete", self.delete, ""),
        ):
            button = QPushButton(text)
            button.setToolTip(tip)
            button.clicked.connect(lambda _=False, run=action: run())
            buttons.addWidget(button)
        buttons.addStretch()
        body = QHBoxLayout()
        body.addWidget(self.list, 1)
        body.addWidget(self.detail, 2)
        layout = QVBoxLayout(self)
        layout.addLayout(body, 1)
        layout.addWidget(self.status)
        layout.addLayout(buttons)
        self.refresh()

    def refresh(self, select=None):
        active = self.tab.settings.value("calibration/device_profile", "") if self.tab.settings else ""
        self.list.clear()
        for profile in self.store.list():
            item = QListWidgetItem(profile.name + ("  ·  in use" if profile.name == active else ""))
            item.setData(Qt.ItemDataRole.UserRole, profile.name)
            self.list.addItem(item)
            if profile.name == (select or active):
                self.list.setCurrentItem(item)
        if self.store.problems:
            self.status.setText("Could not read: " + "; ".join(self.store.problems))

    def current(self):
        item = self.list.currentItem()
        return self.store.get(item.data(Qt.ItemDataRole.UserRole)) if item else None

    def show_profile(self, *_):
        profile = self.current()
        if profile is None:
            self.detail.setText("No profile selected.")
            return

        def confidence(value):
            return "not recorded" if value is None else f"{value:.0%}"

        audio = profile.audio
        offset = "not measured" if audio.offset_ms is None else f"{audio.offset_ms:+.1f} ms ({audio.condition})"
        drift = "" if audio.drift_ppm is None else f", drift {audio.drift_ppm:+.1f} ppm"
        hardware = profile.hardware
        usb = f"{hardware.usb_vendor}:{hardware.usb_product}" if hardware.usb_vendor else "not recorded"
        settings = (
            ", ".join(f"{key.replace('_', ' ')} {value}" for key, value in profile.capture_settings.items())
            or "not recorded"
        )
        self.detail.setText(
            f"<b>{profile.name}</b><br>"
            f"Hardware: USB {usb}{', driver ' + hardware.driver if hardware.driver else ''}"
            f"{', serial ' + hardware.serial if hardware.serial else ''}<br>"
            f"Video: {profile.video_standard}, input {profile.video_input or 'not recorded'}<br>"
            f"Audio input: {profile.audio_input or 'not recorded'}<br>"
            f"Capture settings: {settings}<br>"
            f"Field order: {ORDER_NAMES[profile.field_order.order]} "
            f"(confidence {confidence(profile.field_order.confidence)}, "
            f"{profile.field_order.method or 'no method'})<br>"
            f"Audio: {offset}{drift} (confidence {confidence(audio.confidence)})<br>"
            f"Calibrated: {profile.calibration_date[:16].replace('T', ' ') or 'never'}<br>"
            f"Overall confidence: {confidence(profile.calibration_confidence)}"
            + (f"<br>Notes: {profile.notes}" if profile.notes else "")
        )

    def save_from_tape(self, name=None):
        """Copy this tape's field order decision and latest sync measurement into a device profile."""
        if self.session is None:
            self.status.setText("Choose a recording first.")
            return None
        if name is None:
            existing = self.current()
            name, accepted = QInputDialog.getText(
                self, "Device profile", "Profile name:", text=existing.name if existing else "USB-Live2 composite"
            )
            if not accepted or not name.strip():
                return None
        profile = self.store.get(name.strip()) or profiles.DeviceProfile(name=name.strip())
        decision = calibration.field_order_for(self.session)
        notes = []
        if decision.order in ("tff", "bff") and decision.source in ("recording_analysis", "tape_override"):
            method = "manual" if decision.source == "tape_override" else "analysis"
            profile.record_field_order(
                decision.order, decision.confidence, method, {"session": self.session.name, "why": decision.explanation}
            )
            notes.append(f"field order {decision.order.upper()}")
        sync = profiles.latest_evidence(self.session, "audio-sync")
        if sync and sync.get("offset_ms") is not None and sync.get("verdict") != "unverified":
            profile.record_audio(
                sync["offset_ms"],
                sync.get("drift_ppm"),
                sync.get("condition", "unknown"),
                sync.get("confidence"),
                {"session": self.session.name, "pair_count": sync.get("pair_count")},
            )
            notes.append(f"audio offset {sync['offset_ms']:+.1f} ms")
        if not notes:
            self.status.setText(
                "This tape has no conclusive field order or saved sync measurement yet, so nothing was stored."
            )
            return None
        # Device identity, inputs and settings come from the recording's own provenance record.
        # What it does not say stays as it was in the profile; nothing is guessed.
        recorded = profiles.describe_capture(self.session)
        if recorded["hardware"].usb_vendor:
            profile.hardware = recorded["hardware"]
        for key in ("video_standard", "video_input", "audio_input"):
            if recorded[key]:
                setattr(profile, key, recorded[key])
        settings = dict(recorded["capture_settings"])
        if self.tab.info is not None:
            info = self.tab.info
            settings.update(
                {
                    "width": info.width,
                    "height": info.height,
                    "frame_rate": str(info.fps),
                    "audio_rate": info.sample_rate,
                }
            )
        profile.capture_settings = settings
        try:
            self.store.save(profile)
        except profiles.ProfileError as error:
            self.status.setText(str(error))
            return None
        self.status.setText(f"Saved to “{profile.name}”: {', '.join(notes)}.")
        self.refresh(profile.name)
        return profile

    def use(self):
        profile = self.current()
        if profile is not None and self.tab.settings is not None:
            self.tab.settings.setValue("calibration/device_profile", profile.name)
            self.refresh(profile.name)
            self.tab.changed.emit()

    def import_profile(self, source=None):
        if source is None:
            source, _ = QFileDialog.getOpenFileName(self, "Import device profile", "", "Device profile (*.json)")
            if not source:
                return
        try:
            profile = self.store.import_profile(source)
        except profiles.ProfileError as error:
            self.status.setText(str(error))
            return
        self.status.setText(f"Imported “{profile.name}”.")
        self.refresh(profile.name)

    def export_profile(self, destination=None):
        profile = self.current()
        if profile is None:
            return
        if destination is None:
            destination, _ = QFileDialog.getSaveFileName(
                self, "Export device profile", f"{profile.slug}.json", "Device profile (*.json)"
            )
            if not destination:
                return
        try:
            self.store.export_profile(profile.name, destination)
            self.status.setText(f"Exported to {destination}.")
        except profiles.ProfileError as error:
            self.status.setText(str(error))

    def delete(self, confirmed=False):
        profile = self.current()
        if profile is None:
            return
        if not confirmed and (
            QMessageBox.question(self, "Delete profile", f"Delete the calibration profile “{profile.name}”?")
            != QMessageBox.StandardButton.Yes
        ):
            return
        self.store.delete(profile.name)
        self.status.setText(f"Deleted “{profile.name}”.")
        self.refresh()


# ---------------------------------------------------------------- the tab


class CalibrateTab(QWidget):
    """Pick a recording, then measure and review it."""

    changed = Signal()  # A session's calibration, state or events changed.

    def __init__(self, settings=None, root=None, profile_folder=None):
        super().__init__()
        self.settings = settings
        self.root = root or (lambda: None)
        self.tasks = Tasks(self)
        self.recording: Path | None = None
        self.session_folder: Path | None = None
        self.info = None
        self.source = QComboBox()
        self.source.setMinimumWidth(320)
        self.source.activated.connect(self.source_chosen)
        browse = QPushButton("Open a recording…")
        browse.clicked.connect(self.browse)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh_sources)
        self.about = heading("Choose a recording to calibrate.")
        top = QHBoxLayout()
        top.addWidget(QLabel("Recording"))
        top.addWidget(self.source)
        top.addWidget(browse)
        top.addWidget(refresh)
        top.addWidget(self.about, 1)
        self.field_order = FieldOrderPanel(self)
        self.sync = SyncPanel(self)
        self.timeline = TimelinePanel(self)
        self.profiles = ProfilePanel(self, profile_folder)
        self.pages = QTabWidget()
        self.pages.addTab(self.field_order, "Field order")
        self.pages.addTab(self.sync, "Audio sync")
        self.pages.addTab(self.timeline, "Quality timeline")
        self.pages.addTab(self.profiles, "Device profiles")
        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.pages, 1)
        self.refresh_sources()

    def panels(self):
        return (self.field_order, self.sync, self.timeline, self.profiles)

    def device_profile(self):
        name = self.settings.value("calibration/device_profile", "") if self.settings is not None else ""
        if not name:  # nothing chosen here yet: the default named in Settings, if any
            from . import app_settings

            name = app_settings.value(self, "calibration.default_profile", "")
        return self.profiles.store.get(name) if name else None

    def refresh_sources(self):
        current = str(self.session_folder) if self.session_folder else None
        self.source.blockSignals(True)
        self.source.clear()
        self.source.addItem("Choose a recording…", None)
        root = self.root()
        if root is not None and Path(root).is_dir():
            sessions = sorted(
                (path for path in Path(root).iterdir() if (path / "master.mkv").exists()),
                key=lambda path: (path / "master.mkv").stat().st_mtime,
                reverse=True,
            )
            for path in sessions:
                self.source.addItem(path.name, str(path / "master.mkv"))
        if self.recording is not None:
            index = self.source.findData(str(self.recording))
            if index < 0:
                self.source.addItem(f"{self.recording.name} (opened)", str(self.recording))
                index = self.source.count() - 1
            self.source.setCurrentIndex(index)
        self.source.blockSignals(False)
        return current

    def source_chosen(self):
        path = self.source.currentData()
        if path:
            self.set_recording(Path(path))

    def browse(self):
        start = str(self.root() or Path.home())
        path, _ = QFileDialog.getOpenFileName(self, "Open a recording", start, "Video (*.mkv *.mp4 *.mov *.avi)")
        if path:
            self.set_recording(Path(path))

    def set_recording(self, path):
        """Select a master or any recording file. Its folder holds the calibration evidence."""
        from ..calibration import media

        path = Path(path)
        self.recording, self.session_folder, self.info = path, path.parent, None
        try:
            self.info = media.probe(path)
            self.about.setText(
                f"{timecode(self.info.duration)[:-4]}  ·  {self.info.width}×{self.info.height}  ·  "
                f"{float(self.info.fps):g} frames a second" + ("" if self.info.has_audio else "  ·  no audio track")
            )
        except (media.MediaError, ImportError) as error:
            self.about.setText(str(error))
        self.refresh_sources()
        for panel in self.panels():
            panel.set_recording()

    def busy(self):
        return self.tasks.busy()

    def shutdown(self):
        for panel in self.panels():
            panel.shutdown()
        self.tasks.shutdown()
