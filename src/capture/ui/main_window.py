"""Capture: a desktop app for recording VHS tapes from a PAL USB-Live2.

Run:  capture   (or python3 -m capture, or python3 examples/capture_app.py)

The Record tab drives the same verified pipeline as hardware_capture.py (lossless
FFV1 + PCM master, input audit and post-capture checks) with the preview stall
tests turned off, and adds a live preview while idle, level meters and disk space.
"""

from argparse import Namespace
from datetime import datetime
import html
import json
import logging
import math
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

from PySide6.QtCore import QObject, QRect, QSettings, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QImage, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFormLayout, QGridLayout, QGroupBox, QHBoxLayout,
    QFrame, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox, QPushButton, QScrollArea,
    QSizePolicy, QSpinBox, QTabWidget, QToolButton, QVBoxLayout, QWidget,
)

from ..diagnostics import logs as diagnostics_logs
from ..diagnostics.report import export_diagnostic_report, technical_details
from ..engine import hardware_capture as hardware
from ..engine import preview_check as preview
from ..metadata.atomic import read_json
from ..metadata.session import load_session, update_state
from ..metadata.states import IntegrityState, RecordingState
from ..recording import lifecycle, preservation
from ..recording.guard import RecordingGuard
from ..recovery import RecoveryRefused, recover_session, scan_library
from ..reliability import device as device_guard
from ..reliability import disk as disk_guard
from ..reliability.signal_events import LevelTracker
from ..reliability.workload import PauseSwitch, WorkloadGovernor
from ..settings.paths import default_capture_root
from ..notifications import Event, NotificationSettings, Notifier, RecordingWatch, default_backends
from ..settings.store import SettingsStore
from . import app_settings
from .background_checks import BackgroundChecks
from .calibrate_tab import CalibrateTab
from .conversion_tab import ConvertTab
from .edit_tab import EditTab
from .end_of_tape_control import EndOfTapeControl
from .library_tab import LibraryTab
from .queue_tab import QueueTab
from .single_instance import ALREADY_OPEN, SingleInstance

RESOURCES = Path(__file__).resolve().parents[1] / "resources"
log = logging.getLogger("capture.ui")
STOP_AFTER = [("Until I press Stop", 0), ("1 hour", 3600), ("2 hours (E-120)", 7200),
              ("3 hours (E-180)", 10800), ("4 hours (E-240)", 14400), ("Custom…", -1)]
INPUTS = [("Composite", 0), ("S-Video", 1)]
# The test signal is the engine's generated PAL source: it exercises the whole recording
# path without hardware. Its recordings are marked synthetic and are never tape evidence.
SOURCES = [("USB-Live2", "usb-live2"), ("Test signal (no hardware)", "synthetic")]
FIELD_ORDERS = [("Bottom field first (BFF)", "bff"), ("Top field first (TFF)", "tff")]
# Background for buttons with white text. White on this red is 4.98:1 (WCAG AA); the brighter
# #e53935 used for thin accents such as focus rings and progress bars is only 4.0:1 under text.
ACCENT = "#d32f2f"
ACCENT_HOVER = "#c62828"


# ---------------------------------------------------------------- devices

def find_devices():
    """Return (video_path, alsa_device) for the first USB-Live2, or Nones."""
    video = next((str(path) for path in sorted(Path("/dev/v4l/by-id").glob("*USB-Live2*video-index0"))), None)
    audio = None
    cards = Path("/proc/asound/cards")
    if cards.exists():
        match = re.search(r"^\s*\d+\s+\[(\w+)\s*\]:.*\n.*USB-Live2", cards.read_text(), re.M)
        if match:
            audio = f"hw:CARD={match.group(1)},DEV=0"
    return video, audio


def capture_devices():
    """Every V4L2 capture device on this computer, each with its sound card when one was found."""
    try:
        return device_guard.list_capture_devices()
    except OSError:
        return []


def choose_device(devices, remembered=None):
    """Pick the device to use: the remembered one, else a USB-Live2, else the first with sound."""
    return (device_guard.find_device(devices, stable_id=remembered, video=remembered)
            or next((item for item in devices if "live2" in re.sub(r"[^a-z0-9]", "", f"{item.label}{item.video}".lower())),
                    None)
            or next((item for item in devices if item.audio), None)
            or (devices[0] if devices else None))


def slug(text):
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower() or "tape"


def human_bytes(count):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if count < 1000 or unit == "TB":
            return f"{count:.1f} {unit}" if unit != "B" else f"{count} B"
        count /= 1000


def clock(seconds):
    seconds = max(0, int(seconds))
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


MASTER_BYTES_PER_SECOND = 3.2e6  # Measured: 5.78 GB per 30 min of PAL FFV1 + PCM.


# ---------------------------------------------------------------- idle preview

class IdlePreview:
    """Preview and meters while not recording. Never writes a file."""

    def __init__(self, video, audio, input_index, parity, bridge, synthetic=False):
        self.bridge = bridge
        self.done = threading.Event()
        command = ["ffmpeg", "-hide_banner", "-nostats", "-loglevel", "error", "-nostdin"]
        if synthetic:
            command += ["-re", "-f", "lavfi", "-i", preview.SIGNAL]
            sound = "0:a"
        else:
            command += ["-thread_queue_size", "128", "-f", "v4l2", "-standard", "PAL", "-channel", str(input_index),
                        "-input_format", "yuyv422", "-video_size", "720x576", "-i", video,
                        "-thread_queue_size", "128", "-f", "alsa", "-sample_rate", "48000", "-ch_layout", "stereo",
                        "-i", audio]
            sound = "1:a"
        read, write = os.pipe()
        self.meter = read
        command += ["-filter_complex",
                   f"[0:v]setsar=16/15,{preview.preview_filter(parity, 0)}[screen];"
                   f"[{sound}]aresample={hardware.METER_RATE},aformat=sample_fmts=s16:channel_layouts=stereo[meter]",
                   "-map", "[screen]", "-c:v", "rawvideo", "-f", "fifo", "-fifo_format", "rawvideo",
                   "-queue_size", "2", "-drop_pkts_on_overflow", "1", "pipe:1",
                   "-map", "[meter]", "-c:a", "pcm_s16le", "-f", "fifo", "-fifo_format", "s16le",
                   "-queue_size", "16", "-drop_pkts_on_overflow", "1", f"pipe:{write}"]
        try:
            self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            pass_fds=(write,), start_new_session=True)
        except OSError:
            os.close(read)  # e.g. FFmpeg is not installed: leave nothing open behind the error
            raise
        finally:
            os.close(write)
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        video = self.process.stdout.fileno()
        buffer = bytearray()
        streams = [video, self.meter]
        while streams and not self.done.is_set():
            ready, _, _ = select.select(streams, [], [], 0.2)
            for fd in ready:
                chunk = os.read(fd, preview.RGB_BYTES if fd == video else 65536)
                if not chunk:
                    streams.remove(fd)
                elif fd == video:
                    buffer.extend(chunk)
                    while len(buffer) >= preview.RGB_BYTES:
                        if not self.emit(self.bridge.frame, bytes(buffer[:preview.RGB_BYTES])):
                            return
                        del buffer[:preview.RGB_BYTES]
                elif not self.emit(self.bridge.audio, chunk):
                    return
        if not self.done.is_set():
            error = self.process.stderr.read().decode(errors="replace").strip()
            self.emit(self.bridge.preview_failed, error.splitlines()[-1] if error else "Preview stopped.")

    @staticmethod
    def emit(signal, value):
        """Emit to the window; False once the window has gone (it is closing)."""
        try:
            signal.emit(value)
        except RuntimeError:
            return False
        return True

    def close(self):
        """Release the device; the recorder needs it exclusively."""
        self.done.set()
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.thread.join(timeout=2)
        os.close(self.meter)
        self.process.stdout.close()
        self.process.stderr.close()


# ---------------------------------------------------------------- recording

class Bridge(QObject):
    """Thread-safe hand-off from worker threads to the window."""
    frame = Signal(bytes)
    audio = Signal(bytes)
    status = Signal(dict)
    phase = Signal(str)
    finished = Signal(dict)
    preview_failed = Signal(str)
    health = Signal(object)  # reliability.health.HealthSnapshot, about twice a second
    recovered = Signal(list)  # results of salvaging interrupted recordings
    device_tested = Signal(dict)  # result of the short no-file device test


class Recorder:
    def __init__(self, args, bridge):
        self.args, self.bridge = args, bridge
        self.stop = hardware.StopRequest()
        self.guard = None  # watches disk space, signal and health once the session folder exists
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    # Called by hardware.record() on the worker thread.
    def frame(self, pixels):
        self.bridge.frame.emit(pixels)
        if self.guard:
            self.guard.frame(pixels)

    def audio(self, samples):
        self.bridge.audio.emit(samples)
        if self.guard:
            self.guard.audio(samples)

    def status(self, values):
        self.bridge.status.emit(values)
        if self.guard:
            self.guard.status(values)

    def finish_guard(self, report):
        """Save signal events, release the suspend lock and clear the recording marker."""
        guard, self.guard = self.guard, None
        if guard:
            guard.finish(report)

    def run(self):
        args = self.args
        report = {"errors": []}
        try:
            devices = hardware.preflight(args)
            # A continuation part's folder already exists, holding only its link to the first part.
            args.output.mkdir(parents=True, exist_ok=bool(getattr(args, "continues", None)))
            origin = time.time()
            command = hardware.capture_command(args, origin)
            hardware.write_json(args.output / "session.json", lifecycle.new_session_document({
                "arguments": vars(args), "wallclock_origin": origin, "command": command, "devices": devices,
                "synthetic": args.synthetic, "hardware_verified": False, "app": "capture_app"}))
            # Versions, device identity and settings, saved first so an interrupted capture keeps them.
            notes = [preservation.capture_started(args.output, command, args, origin)]
            self.guard = RecordingGuard(
                args.output, self.stop, video=None if args.synthetic else args.video,
                audio=None if args.synthetic else args.audio, on_health=self.bridge.health.emit,
                display_awake=getattr(args, "display_awake", False),
                disk_policy=(disk_guard.DiskPolicy(**args.disk_policy)
                             if getattr(args, "disk_policy", None) else None)).start()
            self.bridge.phase.emit("recording")
            report = lifecycle.stamp_report(hardware.record(args, origin, command, ui=self, stop=self.stop))
            self.finish_guard(report)
            hardware.write_json(args.output / "report.json", report)
            lifecycle.recording_finished(args.output, report, args.duration)
            # The post-capture check runs as a background job (see background_checks), so the next
            # tape can start now. Until it reaches a verdict the session stays "not yet verified".
            if notes[0]:
                report["preservation_warnings"] = [notes[0]]
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
            log.error("Recording failed: %s", error)
            report.setdefault("errors", []).append(str(error))
            report.setdefault("automatic_checks", "fail")
        except Exception as error:  # noqa: BLE001 - report it and release the window; never hang in "recording"
            diagnostics_logs.report_exception(type(error), error, error.__traceback__, where="the recorder thread")
            report.setdefault("errors", []).append(f"Unexpected error: {type(error).__name__}: {error}")
            report.setdefault("automatic_checks", "fail")
        self.finish_guard(report)
        report["output"] = str(args.output)
        self.bridge.finished.emit(report)


# ---------------------------------------------------------------- widgets

class LevelMeter(QWidget):
    """Stereo peak meter, -60..0 dBFS, with peak hold and a -18 dBFS line."""

    FLOOR = -60.0

    def __init__(self):
        super().__init__()
        self.levels = [self.FLOOR, self.FLOOR]
        self.tracker = LevelTracker()
        self.holds = [(self.FLOOR, 0.0), (self.FLOOR, 0.0)]
        self.setMinimumHeight(46)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        timer = QTimer(self, interval=50)
        timer.timeout.connect(self.decay)
        timer.start()

    def feed(self, samples):
        # The level shown is the sound itself: the device's constant offset is removed first
        # (the USB-Live2 adds one of about -18 dBFS, which would pin a raw meter there).
        level = self.tracker.feed(samples)
        if level is None:
            return
        now = time.monotonic()
        for channel, peak in enumerate((level.left_ac_peak, level.right_ac_peak)):
            db = 20 * math.log10(min(peak, 32768) / 32768) if peak >= 1 else self.FLOOR
            db = max(self.FLOOR, db)
            self.levels[channel] = max(self.levels[channel], db)
            if db >= self.holds[channel][0] or now - self.holds[channel][1] > 2:
                self.holds[channel] = (db, now)
        self.update()

    def decay(self):
        self.levels = [max(self.FLOOR, level - 1.5) for level in self.levels]
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        width, label = self.width(), 18
        span = width - label - 52
        for channel, name in enumerate("LR"):
            top = 4 + channel * 21
            painter.setPen(self.palette().text().color())
            painter.drawText(0, top + 13, name)
            painter.fillRect(label, top, span, 16, QColor(40, 40, 40))
            fraction = (self.levels[channel] - self.FLOOR) / -self.FLOOR
            for stop, colour in ((-18, QColor(46, 160, 67)), (-6, QColor(210, 160, 30)), (0, QColor(210, 50, 50))):
                start = (max(self.FLOOR, {-18: self.FLOOR, -6: -18, 0: -6}[stop]) - self.FLOOR) / -self.FLOOR
                end = min(fraction, (stop - self.FLOOR) / -self.FLOOR)
                if end > start:
                    painter.fillRect(label + int(start * span), top, int((end - start) * span), 16, colour)
            hold = (self.holds[channel][0] - self.FLOOR) / -self.FLOOR
            painter.fillRect(label + int(hold * span) - 1, top, 2, 16, QColor(230, 230, 230))
            reference = label + int((-18 - self.FLOOR) / -self.FLOOR * span)
            painter.fillRect(reference, top - 1, 1, 18, QColor(255, 255, 255, 120))
            text = "−∞" if self.levels[channel] <= self.FLOOR else f"{self.levels[channel]:.0f} dB"
            painter.setPen(self.palette().text().color())
            painter.drawText(label + span + 6, top + 13, text)


class PreviewView(QLabel):
    """The live picture. A new frame only asks for a repaint, so frames that arrive faster
    than the screen can draw them replace each other instead of queueing up behind it."""

    changed = Signal()  # a new picture arrived, or the picture went away

    def __init__(self):
        super().__init__("No picture")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumSize(384, 288)  # Small enough for the Record tab to fit a 1366 x 768 laptop screen.
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setStyleSheet("background: #000; color: #777; border-radius: 10px;")
        self.image = None

    def show_frame(self, pixels):
        if self.image is None:
            self.clear()  # the "No picture" text
        self.image = QImage(pixels, preview.WIDTH, preview.HEIGHT, preview.WIDTH * 3,
                            QImage.Format.Format_RGB888).copy()
        self.update()
        self.changed.emit()

    def clear_frame(self, text):
        self.image = None
        self.setText(text)
        self.changed.emit()

    def paintEvent(self, event):  # noqa: N802 (Qt naming)
        super().paintEvent(event)  # background, and the text while there is no picture
        if self.image is None:
            return
        # Hide the preview's timestamp strip; the picture is shown at 4:3.
        width = min(self.width(), int(self.height() * 4 / 3))
        height = int(width * 3 / 4)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawImage(QRect((self.width() - width) // 2, (self.height() - height) // 2, width, height),
                          self.image, QRect(0, 0, preview.WIDTH, preview.HEIGHT - 8))


def dot(colour):
    """A small status dot for list items."""
    pixmap = QPixmap(16, 16)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor(colour))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(3, 3, 10, 10)
    painter.end()
    return QIcon(pixmap)


def stat_label():
    label = QLabel("—")
    label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    label.setObjectName("stat")
    return label


# ---------------------------------------------------------------- Record tab

SIDE_PANEL_WIDTH = 340  # the Record tab's control panel: never narrower than this
SIDE_PANEL_WIDEST = 460  # nor wider, so the preview always keeps most of the window


class RecordTab(QWidget):
    recorded = Signal(str, bool)  # session folder, checks passed
    saved = Signal(str)  # session folder: the file is finished, its check is still to come

    def __init__(self, settings):
        super().__init__()
        self.settings = settings
        self.bridge = Bridge()
        self.idle = None
        self.closing = False
        self.recorder = None
        self.started = None
        self.output = None
        self.duration = 0

        self.view = PreviewView()
        self.meter = LevelMeter()
        self.signal_light = QLabel()
        self.device_label = QLabel()

        left = QVBoxLayout()
        top = QHBoxLayout()
        top.addWidget(self.signal_light)
        top.addStretch()
        top.addWidget(self.device_label)
        left.addLayout(top)
        left.addWidget(self.view, 1)
        left.addWidget(self.meter)

        self.tape = QLineEdit(placeholderText="e.g. Wedding 1994")
        self.folder = QPushButton()
        self.folder.clicked.connect(self.choose_folder)
        self.stop_after = QComboBox()
        for label, seconds in STOP_AFTER:
            self.stop_after.addItem(label, seconds)
        self.custom = QSpinBox(suffix=" min", minimum=1, maximum=720, value=90)
        self.custom.setVisible(False)
        self.stop_after.currentIndexChanged.connect(
            lambda: self.custom.setVisible(self.stop_after.currentData() == -1))
        self.source = QComboBox()
        for label, value in SOURCES:
            self.source.addItem(label, value)
        self.source.setToolTip("The test signal records generated colour bars and tones, to try Capture "
                               "without a capture device. It is not a tape recording.")
        wanted = os.environ.get("CAPTURE_SOURCE") or settings.value("source", "usb-live2")
        self.source.setCurrentIndex(max(0, self.source.findData(wanted)))
        self.source.currentIndexChanged.connect(self.source_changed)
        self.devices = []
        self.device = QComboBox()
        self.device.setToolTip("Which capture device to record from. Shown when more than one is connected.")
        self.device.activated.connect(self.device_chosen)
        self.test_device = QPushButton("Test")
        self.test_device.setToolTip("Read from the device for three seconds without recording anything, "
                                    "to check that picture and sound arrive.")
        self.test_device.clicked.connect(self.run_device_test)
        self.default_device = self.default_audio = ""  # filled from Settings by app_settings
        self.display_awake = QCheckBox("Keep the screen on while recording")
        self.display_awake.setToolTip("The computer is always kept from sleeping during a recording, also with a laptop's lid closed. "
                                      "Tick this to stop the screen blanking and locking as well.")
        self.display_awake.setChecked(str(settings.value("display_awake", "false")).lower() == "true")
        self.display_awake.toggled.connect(lambda on: settings.setValue("display_awake", "true" if on else "false"))
        self.input = QComboBox()
        for label, index in INPUTS:
            self.input.addItem(label, index)
        self.field = QComboBox()
        for label, value in FIELD_ORDERS:
            self.field.addItem(label, value)
        self.input.currentIndexChanged.connect(self.restart_idle)
        self.field.currentIndexChanged.connect(self.restart_idle)

        form = QFormLayout()
        form.addRow("Tape name", self.tape)
        form.addRow("Save to", self.folder)
        timer_row = QHBoxLayout()
        timer_row.addWidget(self.stop_after, 1)
        timer_row.addWidget(self.custom)
        form.addRow("Stop after", timer_row)
        self.end_of_tape = EndOfTapeControl(settings, (preview.WIDTH, preview.HEIGHT))
        self.end_of_tape.stop_requested.connect(self.end_of_tape_stop)
        form.addRow("End of tape", self.end_of_tape)
        form.addRow("Source", self.source)
        device_row = QHBoxLayout()
        device_row.addWidget(self.device, 1)
        device_row.addWidget(self.test_device)
        self.device_row = QWidget()
        self.device_row.setLayout(device_row)
        device_row.setContentsMargins(0, 0, 0, 0)
        form.addRow("Device", self.device_row)
        self.form = form
        form.addRow("Input", self.input)
        form.addRow("Preview fields", self.field)
        form.addRow(self.display_awake)  # across both columns, so its text is never cut short
        self.form = form

        self.button = QPushButton("●  Record")
        self.button.setMinimumHeight(56)
        self.button.clicked.connect(self.toggle)
        self.style_button("record")

        stats = QGroupBox("Status")
        grid = QGridLayout(stats)
        self.stats = {}
        for row, (key, name) in enumerate((("state", "State"), ("elapsed", "Elapsed"), ("remaining", "Stops in"),
                                           ("size", "Master size"), ("disk", "Disk free"),
                                           ("room", "Room for"), ("av", "On disk A / V"),
                                           ("frames", "Frames"), ("missing", "Missing frames"),
                                           ("fps", "Frame rate"), ("drift", "Audio clock"),
                                           ("device", "Device"))):
            grid.addWidget(QLabel(name), row, 0)
            self.stats[key] = stat_label()
            grid.addWidget(self.stats[key], row, 1)

        self.alerts = QLabel()  # live warnings during a recording: disk space and signal events
        self.alerts.setWordWrap(True)
        self.alerts.setVisible(False)
        self.interrupted = []
        self.asked_to_check = set()
        self.recover_button = QPushButton()
        self.recover_button.setVisible(False)
        self.recover_button.clicked.connect(self.recover_interrupted)
        self.result = QLabel()
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.open_folder = QPushButton("Open folder")
        self.open_folder.setVisible(False)
        self.open_folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.output))))
        self.copy_details = QPushButton("Copy technical details")
        self.copy_details.setToolTip("Copy versions, the session state, errors and recent log lines to the clipboard")
        self.copy_details.setVisible(False)
        self.copy_details.clicked.connect(self.copy_technical_details)
        self.last_report = {}

        right = QVBoxLayout()
        right.addLayout(form)
        right.addWidget(self.button)
        right.addWidget(stats)
        right.addWidget(self.alerts)
        right.addWidget(self.result)
        self.checks_label = QLabel()
        self.checks_label.setWordWrap(True)
        self.checks_label.setStyleSheet("color:#42a5f5")
        self.checks_label.setVisible(False)
        right.addWidget(self.checks_label)
        right.addWidget(self.recover_button)
        self.continue_button = QPushButton("Continue this tape as a new part")
        self.continue_button.setToolTip("Start a new recording linked to the interrupted one. "
                                        "The interrupted recording is kept exactly as it is.")
        self.continue_button.setVisible(False)
        self.continue_button.clicked.connect(self.continue_recording)
        right.addWidget(self.continue_button)
        right.addWidget(self.open_folder)
        right.addWidget(self.copy_details)
        right.addStretch()
        side = QWidget()
        side.setLayout(right)
        self.side = side
        self.fit_side_panel()

        layout = QHBoxLayout(self)
        layout.addLayout(left, 1)
        layout.addWidget(side)

        self.bridge.frame.connect(self.view.show_frame)
        self.bridge.frame.connect(self.end_of_tape.feed_frame)
        self.bridge.audio.connect(self.meter.feed)
        self.bridge.status.connect(self.show_status)
        self.bridge.phase.connect(self.show_phase)
        self.bridge.finished.connect(self.done)
        self.bridge.preview_failed.connect(self.preview_failed)
        self.bridge.health.connect(self.show_health)
        self.bridge.recovered.connect(self.recovery_done)
        self.bridge.device_tested.connect(self.device_test_done)
        self.continue_from = None
        self.testing_device = False
        self.last_health = None
        self.check_note = ""
        self.checks = BackgroundChecks(
            recording=lambda: self.state in ("starting", "recording", "stopping"),
            health=lambda: self.last_health, parent=self)
        self.checks.finished.connect(self.check_finished)
        self.checks.changed.connect(self.show_checks)

        self.root = Path(settings.value("output_root", str(default_capture_root())))
        self.show_folder()
        self.tick = QTimer(self, interval=1000)
        self.tick.timeout.connect(self.refresh_disk)
        self.tick.start()
        self.video, self.audio = self.select_device()
        self.refresh_disk()
        self.set_state("idle")
        QTimer.singleShot(0, self.restart_idle)
        QTimer.singleShot(0, self.find_interrupted)
        QTimer.singleShot(0, self.show_checks)

    # -- helpers
    @staticmethod
    def short(path):
        home = str(Path.home())
        return str(path).replace(home, "~", 1)

    def show_folder(self):
        self.folder.setText("📁  " + "/".join(self.root.parts[-2:]))
        self.folder.setToolTip(str(self.root))

    def style_button(self, mode):
        colour = {"record": ACCENT, "stop": "#3a3d44", "busy": "#2f3238"}[mode]
        self.button.setStyleSheet(f"QPushButton {{ background: {colour}; color: white; font-size: 18px;"
                                  "font-weight: 600; border-radius: 8px; }"
                                  "QPushButton:hover { background: " + (ACCENT_HOVER if mode == "record" else "#44474f") + "; }"
                                  "QPushButton:disabled { color: #9a9ca3; }")

    def set_light(self, colour, text):
        self.signal_light.setText(f"<span style='color:{colour}; font-size:16px'>●</span> {text}")

    def choose_folder(self):
        chosen = QFileDialog.getExistingDirectory(self, "Save captures in", str(self.root))
        if chosen:
            self.root = Path(chosen)
            self.settings.setValue("output_root", chosen)
            self.show_folder()
            self.refresh_disk()
            self.find_interrupted()

    @property
    def synthetic(self):
        return self.source.currentData() == "synthetic"

    def source_changed(self):
        self.settings.setValue("source", self.source.currentData())
        self.input.setEnabled(not self.synthetic and self.state == "idle")
        self.restart_idle()

    def stop_seconds(self):
        value = self.stop_after.currentData()
        return self.custom.value() * 60 if value == -1 else value

    def set_state(self, state):
        self.state = state
        recording = state in ("starting", "recording", "stopping", "checking")
        for widget in (self.tape, self.folder, self.stop_after, self.custom, self.source, self.input, self.field,
                       self.device, self.test_device, self.display_awake):
            widget.setEnabled(not recording)
        self.input.setEnabled(not recording and not self.synthetic)
        self.button.setEnabled(state in ("idle", "recording"))
        self.button.setText({"recording": "■  Stop", "stopping": "Finishing…", "checking": "Checking…",
                             "starting": "Starting…"}.get(state, "●  Record"))
        self.style_button("stop" if state == "recording" else "busy" if recording else "record")
        self.stats["state"].setText({"idle": "Ready", "starting": "Starting", "recording": "Recording",
                                     "stopping": "Finishing file", "checking": "Checking master"}[state])

    def fit_side_panel(self):
        """Make the control panel wide enough for its widest row in the font actually in use.

        A fixed width cut "Monitor only" and the screen option short on a desktop whose font is
        wider than the one the layout was drawn with.
        """
        for widget in (self, self.end_of_tape, self.end_of_tape.mode, self.end_of_tape.after, self.display_awake):
            widget.ensurePolished()
        labels = [self.form.itemAt(row, QFormLayout.ItemRole.LabelRole) for row in range(self.form.rowCount())]
        label_width = max((item.widget().sizeHint().width() for item in labels if item and item.widget()), default=0)
        margins = self.side.layout().contentsMargins()
        edge = margins.left() + margins.right()
        fields = label_width + self.form.horizontalSpacing() + self.end_of_tape.sizeHint().width()
        needed = max(fields, self.display_awake.sizeHint().width()) + edge + 12
        self.side.setFixedWidth(max(SIDE_PANEL_WIDTH, min(needed, SIDE_PANEL_WIDEST)))

    def showEvent(self, event):
        super().showEvent(event)
        self.fit_side_panel()  # fonts and the theme are final only once the tab is shown

    # -- idle preview
    def select_device(self):
        """Refresh the device list and return ``(video, audio)`` for the chosen device, or Nones."""
        self.devices = capture_devices()
        remembered = self.settings.value("device_id", None)
        chosen = choose_device(self.devices, remembered)
        if not remembered and self.default_device:  # the default from Settings, until one is picked here
            wanted = os.path.realpath(self.default_device)
            chosen = next((item for item in self.devices if os.path.realpath(item.video) == wanted), chosen)
        self.device.blockSignals(True)
        self.device.clear()
        for item in self.devices:
            self.device.addItem(item.label + ("" if item.audio else " (no sound found)"), item.stable_id or item.video)
        if chosen:
            self.device.setCurrentIndex(self.devices.index(chosen))
        self.device.blockSignals(False)
        self.device.setVisible(len(self.devices) > 1)
        legacy = find_devices()  # The USB-Live2 lookup proven on the hardware; kept as the first answer for it.
        if legacy[0] and (not chosen or os.path.realpath(chosen.video) == os.path.realpath(legacy[0])):
            self.form.setRowVisible(self.device_row, not self.synthetic)  # the "Device" label goes with it
            return legacy[0], self.default_audio or legacy[1]
        self.form.setRowVisible(self.device_row, bool(chosen) and not self.synthetic)
        if not chosen:
            return legacy
        return chosen.video, self.default_audio or chosen.audio

    def device_chosen(self, index):
        self.settings.setValue("device_id", self.device.itemData(index))
        self.restart_idle()

    def run_device_test(self):
        """Read from the device for a few seconds without writing a file, and say what arrived."""
        if self.state != "idle" or self.testing_device or not self.video:
            return
        self.testing_device = True
        self.test_device.setEnabled(False)
        self.button.setEnabled(False)
        if self.idle:  # The preview holds the device; it comes back after the test.
            self.idle.close()
            self.idle = None
        self.view.clear_frame("Testing the capture device…")
        target = device_guard.CaptureDevice(self.device.currentText() or "Capture device", self.video, self.audio)
        channel = self.input.currentData()

        def work():
            try:
                result = device_guard.check_device(target, channel=channel)
            except Exception as error:  # noqa: BLE001 - a failed test must still give the window back
                result = {"ok": False, "frames": 0, "problems": [f"The test could not run: {error}"], "log_tail": ""}
            self.bridge.device_tested.emit(result)

        threading.Thread(target=work, daemon=True).start()

    def device_test_done(self, result):
        self.testing_device = False
        self.test_device.setEnabled(True)
        if result.get("ok"):
            text = (f"<b style='color:#66bb6a'>✔ The device is working.</b> {result['frames']} pictures arrived in "
                    "3 seconds, with sound. Nothing was recorded.")
        else:
            text = "<b style='color:#ffa726'>⚠ Device test found a problem.</b><br>" + "<br>".join(
                html.escape(problem) for problem in result.get("problems") or ["No pictures arrived."])
        log.log(logging.INFO if result.get("ok") else logging.WARNING, "Device test: %s %s", result.get("frames"),
                result.get("problems") or "ok")
        if self.state == "idle":
            self.result.setText(text)
            self.set_state("idle")
            self.restart_idle()

    def offer_continuation(self, session, announce=True):
        """Offer to record the rest of an interrupted tape as a new part (also after a restart).

        Returns a plain-language reason when the session cannot be continued, otherwise ``None``.
        """
        session = Path(session)
        if self.state != "idle":
            return "A recording is in progress."
        try:
            state = load_session(session).state
        except (OSError, ValueError):
            return "This recording's details cannot be read."
        if state.recording not in (RecordingState.INTERRUPTED, RecordingState.RECOVERED):
            return "Only a recording that was interrupted can be continued as a new part."
        if not self.has_master(session):
            return "Nothing was recorded here, so there is nothing to continue."
        if not device_guard.is_last_part(session):
            return "This recording already has a later part. Continue from the last part instead."
        stored = read_json(session / "tape.json", {})
        name = (stored.get("tape") if isinstance(stored, dict) else None) or session.name
        report = read_json(session / "report.json", {})
        causes = ((report.get("reliability") or {}).get("failure_causes") or []) if isinstance(report, dict) else []
        why = causes[0]["message"] if causes else "It ended before it was stopped."
        self.output = session
        self.tape.setText(name)
        self.continue_button.setText(f"Continue “{name}” as a new part")
        self.continue_button.setVisible(True)
        self.open_folder.setVisible(True)
        if announce:
            self.result.setText(
                f"<b style='color:#ffa726'>⚠ The recording of “{html.escape(name)}” was interrupted.</b> "
                f"{html.escape(why)} What was recorded is saved and has not been changed.<br>"
                "When the player and the capture device are ready, press <b>Continue</b> below to record the rest "
                "of the tape as a linked part. To record a different tape, change the name and press Record.")
        log.info("Continuation offered for %s", session)
        return None

    def offer_latest_continuation(self):
        """At startup: if the newest recording in the folder was interrupted, offer to continue it."""
        if self.state != "idle" or self.output is not None:
            return
        try:
            sessions = [path for path in self.root.iterdir() if (path / "session.json").is_file()]
        except OSError:
            return
        if sessions:
            newest = max(sessions, key=lambda path: (path / "session.json").stat().st_mtime)
            self.offer_continuation(newest)

    def continue_recording(self):
        """Record the rest of an interrupted tape into a new, linked session."""
        if self.state != "idle" or not self.output or not self.output.exists():
            return
        self.continue_from = self.output
        self.toggle()
        self.continue_from = None

    def restart_idle(self):
        if self.state != "idle" or self.closing or self.testing_device:
            return
        if self.idle:
            self.idle.close()
            self.idle = None
        if self.synthetic:
            self.video = self.audio = None
            self.device_label.setText("Test signal · PAL 576i")
            self.set_light("#ffa726", "Test signal (not a tape)")
        else:
            self.video, self.audio = self.select_device()
            if not self.video or not self.audio:
                self.device_label.setText("USB-Live2 not found")
                self.set_light("#ef5350", "No capture device")
                self.view.clear_frame("Plug in the USB-Live2")
                QTimer.singleShot(3000, self.restart_idle)
                return
            self.device_label.setText(f"USB-Live2 · {self.input.currentText()} · PAL 576i")
            self.set_light("#66bb6a", "Preview")
        try:
            self.idle = IdlePreview(self.video, self.audio, self.input.currentData(), self.field.currentData(),
                                    self.bridge, synthetic=self.synthetic)
        except OSError as error:
            self.preview_failed(str(error))

    def preview_failed(self, message):
        if self.state != "idle":
            return
        self.set_light("#ffa726", "Preview stopped")
        self.view.clear_frame(f"Preview stopped:\n{message}\nRetrying…")
        if self.idle:
            self.idle.close()
            self.idle = None
        QTimer.singleShot(3000, self.restart_idle)

    # -- recording
    def toggle(self):
        if self.state == "recording":
            self.recorder.stop.request("stop button")
            log.info("Stop requested by the operator")
            self.set_state("stopping")
            return
        name = self.tape.text().strip()
        if not name:
            self.tape.setFocus()
            self.result.setText("<b>Give the tape a name first.</b>")
            return
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
        output = self.root / f"{slug(name)}-{stamp}"
        suffix = 2
        while output.exists():
            output = self.root / f"{slug(name)}-{stamp}-{suffix}"
            suffix += 1
        self.duration = self.stop_seconds()
        if not self.synthetic and (not self.video or not self.audio):
            self.result.setText("<b>No capture device.</b> Plug in the USB-Live2, or choose the test signal as the "
                                "source to try Capture without it.")
            return
        chosen = app_settings.recording_settings(self.window())
        # The same reserve and limits as the watch during the recording (Settings), not the defaults.
        policy = disk_guard.DiskPolicy(**chosen["disk_policy"]) if chosen else disk_guard.DEFAULT_POLICY
        space = disk_guard.preflight(self.root, self.duration or None, policy)
        if space.storage != disk_guard.STORAGE_OK:
            self.result.setText(f"<b>Cannot use this folder.</b><br>{html.escape(str(self.root))}<br>"
                                f"{html.escape(space.message)}")
            return
        if space.level == disk_guard.STOP:
            answer = QMessageBox.warning(self, "Not enough disk space",
                                         f"{space.message}\n\nRecord anyway? Recording will stop by itself, "
                                         "with the master finished properly, before the disk fills.",
                                         QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
        continues = None
        if self.continue_from:
            try:  # Created only now, after every check above, so a refused start leaves no empty part.
                output = device_guard.continuation_folder(self.continue_from, "continued after an interruption")
            except OSError as error:
                self.result.setText(f"<b>Cannot create the next part.</b><br>{html.escape(str(error))}")
                return
            continues = self.continue_from.name
        if self.idle:
            self.idle.close()
            self.idle = None
        self.output = output
        self.continue_button.setVisible(False)
        self.result.setText("")
        self.open_folder.setVisible(False)
        self.copy_details.setVisible(False)
        self.recover_button.setVisible(False)
        self.alerts.setVisible(False)
        for key in ("frames", "missing", "fps", "drift", "device"):
            self.stats[key].setText("—")
        log.info("Recording started: %s (duration %s s, input %s)", output, self.duration, self.input.currentText())
        self.set_state("starting")
        self.set_light("#ef5350", "REC")
        args = Namespace(list_devices=False, video=self.video, audio=self.audio, input=self.input.currentData(),
                         field_order=self.field.currentData(), output=output, duration=self.duration,
                         stall_after=0, stall_every=60, headless=True, synthetic=self.synthetic, review_clips=False,
                         meter=True, display_awake=self.display_awake.isChecked(), continues=continues)
        if chosen:
            # The screen stays on if either this tab's box or the Settings window asks for it.
            args.display_awake = args.display_awake or chosen["display_awake"]
            args.disk_policy = chosen["disk_policy"]
        try:
            (output.parent).mkdir(parents=True, exist_ok=True)
        except OSError as error:
            self.result.setText(f"<b>Cannot create the recordings folder.</b><br>{html.escape(str(error))}")
            self.set_state("idle")
            self.restart_idle()
            return
        self.tape_info = {"tape": name, "started": datetime.now().isoformat(timespec="seconds")}
        if self.synthetic:
            self.tape_info["synthetic"] = True
        if continues:
            self.tape_info["continues"] = continues
        self.started = time.monotonic()
        self.last_health = None
        self.end_of_tape.start()
        self.recorder = Recorder(args, self.bridge)

    def show_phase(self, phase):
        if phase == "recording":
            self.set_state("recording")
            if self.output.exists():
                lifecycle.write_tape(self.output, self.tape_info)

    def show_status(self, values):
        elapsed = values["elapsed"]
        self.stats["elapsed"].setText(clock(elapsed))
        self.stats["remaining"].setText(clock(self.duration - elapsed) if self.duration else "—")
        disk = values.get("on_disk", {})
        if disk:
            self.stats["av"].setText(f"{clock(disk.get('audio', 0))} / {clock(disk.get('video', 0))}")
        if values.get("stopping") and self.state == "recording":
            self.set_state("stopping")
        if self.state == "recording":
            self.end_of_tape.tick(elapsed)

    def end_of_tape_stop(self):
        """The end-of-tape monitor's countdown ran out: stop exactly as the Stop button does."""
        if self.state == "recording" and self.recorder is not None:
            self.recorder.stop.request("end of tape")
            log.info("Stop requested by the end-of-tape monitor")
            self.set_state("stopping")

    def show_health(self, health):
        """Live capture health from the recording guard (what is on disk, not what is on screen)."""
        if self.state not in ("recording", "stopping"):
            return
        self.last_health = health
        self.stats["frames"].setText(f"{health.video_frames:,}")
        colour = "#ef5350" if health.missing_frames else "#66bb6a"
        self.stats["missing"].setText(f"<span style='color:{colour}'>{health.missing_frames}</span>"
                                      + (f" · {health.suspected_repeats} still" if health.suspected_repeats else ""))
        self.stats["missing"].setToolTip("Missing frames are gaps in the stored video timestamps (proven).\n"
                                         "'Still' counts stretches where the picture did not change, which can "
                                         "also be a still image on the tape.")
        if health.frames_per_second is not None:
            self.stats["fps"].setText(f"{health.frames_per_second:.2f} fps")
        if health.audio_clock_deviation_seconds is not None:
            self.stats["drift"].setText(f"{health.audio_clock_deviation_seconds * 1000:+.1f} ms")
        if health.device_connected is not None:
            self.stats["device"].setText("Connected" if health.device_connected else
                                         "<span style='color:#ef5350'>Disconnected</span>")
        if health.recording_seconds_remaining is not None:
            self.stats["room"].setText(f"{health.recording_seconds_remaining / 3600:.1f} h of tape")
        lines = []
        if health.disk_level in ("warning", "critical", "stop") and self.recorder and self.recorder.guard:
            message = self.recorder.guard.disk.last.message
            lines.append(f"<span style='color:{'#ffa726' if health.disk_level == 'warning' else '#ef5350'}'>"
                         f"⚠ {message}</span>")
        for event in health.active_signal_events:
            colour = {"severe": "#ef5350", "warning": "#ffa726"}.get(event["severity"], "#9a9ca3")
            lines.append(f"<span style='color:{colour}'>● {event['message']}</span>")
        if health.clipping and not any(e["kind"] == "audio_clipping" for e in health.active_signal_events):
            lines.append("<span style='color:#ffa726'>● The sound is clipping.</span>")
        self.alerts.setText("<br>".join(lines))
        self.alerts.setVisible(bool(lines))

    # -- when to check a finished recording (Settings, "Check a recording when it finishes")
    def check_mode(self):
        mode = app_settings.value(self, "verification.after_recording", "automatic")
        return mode if mode in ("automatic", "ask", "postpone") else "automatic"

    def check_now(self):
        """Whether the recording just saved is checked straight away. Postponing never skips the check:
        the recording stays marked as not yet checked until the check has run."""
        mode = self.check_mode()
        if mode != "ask":
            return mode == "automatic"
        answer = QMessageBox.question(
            self, "Check this recording now?",
            "The recording is saved. Check the master now, in the background?\n\n"
            "If you choose No it stays marked as not yet checked until you start the check from Diagnostics.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes)
        return answer == QMessageBox.StandardButton.Yes

    # -- interrupted recordings
    def find_interrupted(self):
        """Look for recordings in the capture folder that were cut off (crash, power loss, unplugged disk)."""
        if self.state != "idle":
            return
        findings = scan_library(self.root)
        self.interrupted = [finding for finding in findings
                            if finding.status == "interrupted" and finding.needs_recovery]
        # Recordings with a whole master that was never checked are checked as the setting says. That
        # includes interrupted ones: a device unplugged, or Capture closed or crashed while FFmpeg
        # finished the file. Their result still says the recording was interrupted.
        unchecked = [finding.path for finding in findings
                     if getattr(finding, "needs_check", finding.status == "verification_pending")
                     and finding.path not in self.checks.unfinished()]
        if unchecked and self.check_mode() == "automatic":
            for path in unchecked:
                self.checks.add(path)
        elif unchecked and self.check_mode() == "ask":
            self.ask_to_check([path for path in unchecked if path not in self.asked_to_check])
        count = len(self.interrupted)
        self.recover_button.setVisible(bool(count))
        self.recover_button.setEnabled(True)
        if count:
            names = ", ".join(Path(finding.path).name for finding in self.interrupted[:3])
            self.recover_button.setText(f"Recover {count} interrupted recording{'s' if count > 1 else ''}…")
            self.recover_button.setToolTip(f"{names}{'…' if count > 3 else ''}\nThe original files are never changed; "
                                           "what survived is copied into a separate file.")
            log.warning("Interrupted recordings found in %s: %s", self.root, names)
        self.offer_latest_continuation()

    def ask_to_check(self, sessions):
        """Ask once per recording whether the ones found unchecked should be checked now."""
        if not sessions:
            return
        self.asked_to_check.update(sessions)
        names = ", ".join(Path(session).name for session in sessions[:5])
        answer = QMessageBox.question(
            self, "Check these recordings now?",
            f"{len(sessions)} saved recording{'s have' if len(sessions) > 1 else ' has'} not been checked yet: "
            f"{names}{'…' if len(sessions) > 5 else ''}.\n\nCheck now, in the background?\n\n"
            "If you choose No they stay marked as not yet checked until you start the check from Diagnostics.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes)
        if answer == QMessageBox.StandardButton.Yes:
            for session in sessions:
                self.checks.add(session)

    def recover_interrupted(self):
        sessions = [finding.path for finding in self.interrupted]
        self.recover_button.setEnabled(False)
        self.recover_button.setText("Recovering…")

        def work():
            results = []
            for session in sessions:
                try:
                    results.append((session, recover_session(session)))
                except RecoveryRefused as error:
                    results.append((session, {"outcome": "refused", "problems": [str(error)]}))
                except Exception as error:  # noqa: BLE001 - one bad session must not stop the others
                    log.exception("Recovery of %s failed", session)
                    results.append((session, {"outcome": "failed", "problems": [str(error)]}))
            self.bridge.recovered.emit(results)

        threading.Thread(target=work, daemon=True).start()

    def recovery_done(self, results):
        lines = []
        for session, result in results:
            name = html.escape(Path(session).name)
            if result.get("outcome") == "recovered":
                try:
                    update_state(session, reason=f"recovery attempt {result.get('attempt')}", live=False,
                                 recording=RecordingState.RECOVERED)
                except (OSError, ValueError) as error:
                    log.warning("Could not store the recovered state for %s: %s", session, error)
                check = {"matches_input_audit": "matches what was captured",
                         "no_audit_evidence": "could not be compared with the capture",
                         "mismatch": "differs from what was captured"}.get(result.get("content_check"), "not checked")
                lines.append(f"<b>{name}</b>: {clock(result.get('survived_seconds', 0))} recovered into "
                             f"{result.get('recovered_file')}; it {check}. The recording is incomplete. "
                             "It can now be played from the Library and converted.")
            else:
                lines.append(f"<b>{name}</b>: could not be recovered. "
                             + html.escape(" ".join(result.get("problems", [])[:2])))
            log.info("Recovery of %s: %s", session, result.get("outcome"))
        self.result.setText("<br>".join(lines))
        self.find_interrupted()

    def refresh_disk(self):
        try:
            usage = shutil.disk_usage(self.root if self.root.exists() else self.root.parent)
        except OSError:
            return
        self.stats["disk"].setText(human_bytes(usage.free))
        self.stats["room"].setText(f"{usage.free / MASTER_BYTES_PER_SECOND / 3600:.1f} h of tape")
        if self.output and (self.output / "master.mkv").exists():
            self.stats["size"].setText(human_bytes((self.output / "master.mkv").stat().st_size))

    def done(self, report):
        """The recorder thread has ended: the file is finished (or the recording never started)."""
        self.recorder = None
        self.last_health = None
        self.end_of_tape.finish(self.output)
        self.refresh_disk()
        self.alerts.setVisible(False)
        exists = bool(self.output and self.output.exists())
        if exists and not self.has_master(self.output):
            self.show_not_started(report)
        elif exists and "automatic_checks" not in report and (self.output / "report.json").is_file():
            # Saved; the check runs in the background so the next tape can start now.
            check_now = self.check_now()
            text = ("<b style='color:#66bb6a'>✔ Saved.</b> The master is being checked in the background. "
                    "You can start the next tape now." if check_now else
                    "<b style='color:#66bb6a'>✔ Saved.</b> <b>Not yet checked.</b> Start the check when you are "
                    "ready with Diagnostics, \"Check recordings not yet checked\".")
            if self.tape_info.get("synthetic"):
                text += " Test signal, not a tape."
            self.result.setText(self.interruption_headline(report) + text + self.outcome_notes(report))
            self.last_report = report
            self.open_folder.setVisible(True)
            self.copy_details.setVisible(False)
            log.info("Recording saved, check %s: %s", "queued" if check_now else "postponed", self.output)
            # Details saved in the Library or by the Queue tab while the tape played are kept.
            lifecycle.write_tape(self.output, dict(
                self.stored_tape_info(self.output, self.tape_info),
                finished=datetime.now().isoformat(timespec="seconds"), checks="pending"))
            if check_now:
                self.checks.add(self.output)
            self.continue_button.setVisible(load_session(self.output).state.recording is RecordingState.INTERRUPTED)
            self.saved.emit(str(self.output))
        else:
            self.show_outcome(self.output, report)
        self.set_state("idle")
        self.restart_idle()

    @staticmethod
    def has_master(folder):
        try:
            return (Path(folder) / "master.mkv").stat().st_size > 0
        except OSError:
            return False

    @staticmethod
    def stored_tape_info(folder, fallback):
        """What tape.json holds now (it may have been edited since the start), else ``fallback``."""
        stored = read_json(Path(folder) / "tape.json", {})
        if isinstance(stored, dict) and stored.get("tape"):
            return {key: value for key, value in stored.items() if not key.startswith("schema")}
        return dict(fallback)

    def show_not_started(self, report):
        """The recorder ended without writing a master: say so plainly, never "Saved"."""
        folder = self.output
        try:
            log_text = (folder / "capture.log").read_text(encoding="utf-8", errors="replace")
        except OSError:
            log_text = ""
        why = device_guard.explain_start_failure(log_text)
        self.result.setText("<b style='color:#ef5350'>✘ The recording did not start. Nothing was saved.</b><br>"
                            + html.escape(why))
        self.last_report = report
        self.open_folder.setVisible(False)
        self.copy_details.setVisible(True)
        self.continue_button.setVisible(False)
        log.warning("Recording did not start: %s — %s; errors: %s", folder, why, report.get("errors") or "none")
        try:
            update_state(folder, integrity=IntegrityState.FAILED, reason="the recording did not start")
        except (OSError, ValueError) as error:
            log.warning("Could not store the outcome for %s: %s", folder, error)
        self.recorded.emit(str(folder), False)

    @staticmethod
    def interruption_headline(report):
        """Say first, in plain words, why a recording ended by itself (for example: device unplugged)."""
        causes = (report.get("reliability") or {}).get("failure_causes") or []
        if not causes:
            return ""
        return (f"<b style='color:#ffa726'>⚠ Recording stopped: {html.escape(causes[0]['message'])}</b> "
                "What was recorded up to then is saved.<br>")

    @staticmethod
    def outcome_notes(report):
        text = ""
        for note in report.get("preservation_warnings", []):
            text += f"<br><span style='color:#ffa726'>⚠ {html.escape(note)}</span>"
        if (report.get("stop") or {}).get("reason") == "end of tape":
            text += ("<br>Stopped automatically: the picture stayed blank, so the tape was taken to have ended. "
                     "The blank section is kept in the master.")
        reliability = report.get("reliability") or {}
        if reliability.get("disk_stop"):
            text += "<br>Recording was stopped because the disk was almost full."
        for cause in reliability.get("failure_causes", [])[1:]:  # The first is the headline.
            text += f"<br>{html.escape(cause['message'])}"
        if reliability.get("signal_events"):
            text += (f"<br>{reliability['signal_events']} signal event"
                     f"{'s were' if reliability['signal_events'] > 1 else ' was'} noted for review.")
        for hiccup in report.get("hiccups", []):
            at = f"{int(hiccup.get('at_seconds', 0) // 60)}:{int(hiccup.get('at_seconds', 0) % 60):02d}"
            if hiccup.get("kind") == "clock_changed":
                text += (f"<br>The computer's clock was changed at {at}. Recording carried on; the check looks "
                         "at the picture and sound around that point.")
            else:
                text += (f"<br>Writing to the disk fell behind at {at}"
                         + (f" for about {hiccup['seconds']:.0f} s" if hiccup.get("seconds") else "")
                         + ". Recording carried on; the check shows whether anything was lost.")
        if report.get("preview_glitches"):
            text += "<br>The live view skipped briefly. The recording itself is not affected."
        return text

    def check_finished(self, folder, problem):
        """A background check ended. ``problem`` is set when it could not reach a verdict."""
        folder = Path(folder)
        if not folder.exists():
            return
        if problem:
            try:  # Never leave the session saying "checking" when nothing is checking it.
                update_state(folder, integrity=IntegrityState.INCONCLUSIVE, reason="the check did not finish")
            except (OSError, ValueError) as error:
                log.warning("Could not store the check outcome for %s: %s", folder, error)
        report = read_json(folder / "report.json", {})
        self.show_outcome(folder, report if isinstance(report, dict) else {}, problem)

    def show_checks(self):
        text = self.checks.describe() or self.check_note
        self.checks_label.setText(text)
        self.checks_label.setVisible(bool(text))

    def show_outcome(self, folder, report, problem=""):
        """Show and store the final answer for a session: recording outcome and master integrity."""
        exists = bool(folder and folder.exists())
        live = folder == self.output  # Otherwise a newer recording owns the result area.
        tape_info = getattr(self, "tape_info", {}) if live else {}
        if exists:
            tape_info = self.stored_tape_info(folder, tape_info)
        # Recording outcome and master integrity are separate answers; show both.
        state = load_session(folder).state if exists else None
        integrity = state.integrity if state else IntegrityState.FAILED
        if not state or (report.get("errors") and integrity is not IntegrityState.FAILED and not problem):
            integrity = IntegrityState.FAILED  # e.g. the recorder could not start
        loss = report.get("signal_loss") if isinstance(report.get("signal_loss"), dict) else {}
        signal_lost = bool(loss.get("explained")) and integrity is IntegrityState.PASSED
        device_loss = report.get("device_loss") if isinstance(report.get("device_loss"), dict) else {}
        if integrity is IntegrityState.PASSED:
            text = "<b style='color:#66bb6a'>✔ Saved and checked.</b>"
            if signal_lost:
                times = ", ".join(f"{clock(item['start'])} to {clock(item['end'])}" for item in loss["losses"][:6])
                more = len(loss["losses"]) - 6
                text = ("<b style='color:#ffa726'>⚠ Saved, but the picture signal was lost.</b> "
                        f"Everything that arrived is in the master and it passed its checks. Signal lost at: {times}"
                        f"{f' and {more} more' if more > 0 else ''}. About "
                        f"{max(1, round(loss.get('video_seconds_missing', 0) * 25))} pictures are missing there; "
                        "the sound is complete. Check the cables or the tape at those times.")
            if tape_info.get("synthetic"):
                text += " Test signal, not a tape."
            if state.recording is RecordingState.STOPPED_EARLY:
                text += " Stopped before the timer."
            elif state.recording is RecordingState.INTERRUPTED:
                text = ("<b style='color:#ffa726'>⚠ Recording was interrupted.</b> "
                        "What was saved passed its checks.")
                if device_loss.get("explained"):
                    text += (" The errors the device caused as it went are kept in the recording's report; "
                             "they do not affect the saved file.")
            clock_info = report.get("audio_clock", {})
            if clock_info:
                text += (f"<br>Audio tracks the device clock to "
                         f"{max(abs(clock_info['master_minus_device_start_seconds']), abs(clock_info['master_minus_device_end_seconds'])) * 1000:.1f} ms.")
        elif integrity is IntegrityState.FAILED:
            text = "<b style='color:#ef5350'>✘ Checks failed.</b><br>" + "<br>".join(
                html.escape(str(error)) for error in report.get("errors", [])[:5])
            if device_loss.get("why_not"):
                text += ("<br>Losing the capture device does not explain all of this: "
                         f"{html.escape(str(device_loss['why_not']))}.")
        else:
            text = (f"<b style='color:#ffa726'>⚠ {integrity.label}.</b> "
                    "The recording is saved but has not been verified.")
            if problem:
                text += f"<br>{html.escape(problem)}"
        text = self.interruption_headline(report) + text + self.outcome_notes(report)
        problem_found = integrity is not IntegrityState.PASSED or signal_lost or (
            state and state.recording is RecordingState.INTERRUPTED)
        if live:
            self.result.setText(text)
            self.last_report = report
            self.open_folder.setVisible(exists)
            self.copy_details.setVisible(bool(problem_found))
            self.continue_button.setVisible(
                bool(state and state.recording is RecordingState.INTERRUPTED and self.state != "recording"))
            self.check_note = ""
        else:
            verdict = {IntegrityState.PASSED: "passed its checks", IntegrityState.FAILED: "failed its checks"}.get(
                integrity, "could not be checked")
            if signal_lost:
                verdict = "is saved, but the picture signal was lost during it"
            self.check_note = f"{tape_info.get('tape') or folder.name} {verdict}. See the Library."
        self.show_checks()
        log.log(logging.WARNING if problem_found else logging.INFO, "Recording finished: %s — %s; errors: %s", folder,
                state.summary() if state else "no session folder", report.get("errors") or problem or "none")
        if exists:
            # "checks" keeps its old meaning for older readers: the master's integrity only.
            checks = {IntegrityState.PASSED: "pass", IntegrityState.FAILED: "fail"}.get(integrity, integrity.value)
            if signal_lost:
                checks = "signal_loss"  # Never a plain pass: the master is intact but the tape's signal dropped out.
            info = dict(tape_info, checks=checks)
            info.setdefault("finished", datetime.now().isoformat(timespec="seconds"))
            lifecycle.write_tape(folder, info)
            self.recorded.emit(str(folder), integrity is IntegrityState.PASSED)

    def technical_details(self):
        session = self.output if self.output and self.output.exists() else None
        return technical_details(session, error="\n".join(self.last_report.get("errors", [])) or None)

    def copy_technical_details(self):
        QApplication.clipboard().setText(self.technical_details())
        self.copy_details.setText("Copied ✓")
        QTimer.singleShot(2000, lambda: self.copy_details.setText("Copy technical details"))

    def busy(self):
        return self.state != "idle"

    def shutdown(self):
        self.closing = True  # no more preview restarts from pending timers
        self.checks.shutdown()  # A check that was running starts again the next time the app runs.
        if self.idle:
            self.idle.close()
            self.idle = None


# ---------------------------------------------------------------- Library tab

# ---------------------------------------------------------------- window

class CrashNotifier(QObject):
    """Carries crash reports from any thread to the window's thread."""
    crashed = Signal(str, object)


class ScrollingTabs(QTabWidget):
    """Tabs whose pages scroll when the window is smaller than a page needs.

    Without this the window could not be made smaller than its largest tab (about 1300 x 800),
    which put buttons off the screen of a small laptop. Callers keep using the page widgets:
    ``currentWidget`` and ``setCurrentWidget`` speak of pages, not of the scroll areas.
    """

    def __init__(self):
        super().__init__()
        self.areas = {}

    def addTab(self, page, label):  # noqa: N802 - Qt's name
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setWidget(page)
        self.areas[page] = area
        return super().addTab(area, label)

    def page(self, index):
        area = super().widget(index)
        return area.widget() if isinstance(area, QScrollArea) else area

    def currentWidget(self):  # noqa: N802 - Qt's name
        return self.page(self.currentIndex())

    def setCurrentWidget(self, page):  # noqa: N802 - Qt's name
        super().setCurrentWidget(self.areas.get(page, page))


class MainWindow(QMainWindow):
    def __init__(self, settings=None, store=None):
        super().__init__()
        self.setWindowTitle("Capture")
        self.setWindowIcon(QIcon(str(RESOURCES / "capture.svg")))
        self.settings = settings if settings is not None else QSettings("Capture", "Capture")
        self.crash_notifier = CrashNotifier()
        self.crash_notifier.crashed.connect(self.show_crash)
        self.crash_dialog = None
        tabs = ScrollingTabs()
        self.record = RecordTab(self.settings)
        tabs.addTab(self.record, "Record")
        self.convert = ConvertTab(self.settings, lambda: self.record.root)
        self.record.recorded.connect(self.convert.recorded)
        # Conversions give way to a recording that shows strain, and carry on when it is steady again.
        self.conversion_governor = WorkloadGovernor()
        self.conversion_switch = PauseSwitch(SimpleNamespace(
            running=self.convert.running, pause=self.convert.pause_for_recording,
            resume=self.convert.resume_after_recording))
        self.workload_timer = QTimer(self, interval=1000)
        self.workload_timer.timeout.connect(self.govern_conversions)
        self.workload_timer.start()
        tabs.addTab(self.convert, "Convert")
        self.library = LibraryTab(self.record)
        self.record.saved.connect(lambda *_: self.library.refresh())  # listed while its check runs
        tabs.addTab(self.library, "Library")
        self.edit = EditTab(lambda: self.record.root)
        self.edit.recording_active = self.record.busy
        self.record.recorded.connect(lambda *_: self.edit.refresh())
        tabs.addTab(self.edit, "Edit")
        self.queue = QueueTab(self.record)
        tabs.addTab(self.queue, "Queue")
        self.calibrate = CalibrateTab(self.settings, lambda: self.record.root)
        self.record.recorded.connect(lambda *_: self.calibrate.refresh_sources())
        self.calibrate.changed.connect(self.library.refresh)
        tabs.addTab(self.calibrate, "Calibrate")
        convert = QPushButton("Convert…")
        convert.setToolTip("Make a viewing copy of the selected recording")
        convert.clicked.connect(lambda: self.open_in_convert(tabs))
        self.library.add_action(convert)
        resume = QPushButton("Continue tape…")
        resume.setToolTip("Record the rest of an interrupted tape as a new part linked to the selected recording")
        resume.clicked.connect(lambda: self.continue_from_library(tabs))
        self.library.add_action(resume)
        self.library.edit_requested.connect(lambda path: self.open_in_edit(tabs, path))
        self.tabs = tabs
        # Desktop notifications. Never sent from an offscreen (test) session; they never block the recorder.
        try:
            stored = json.loads(self.settings.value("notifications", "{}") or "{}")
        except (TypeError, ValueError):
            stored = {}
        offscreen = QApplication.platformName() == "offscreen"
        self.notifier = Notifier(NotificationSettings.from_dict(stored), [] if offscreen else default_backends())
        # Signal loss, low disk space and device disconnection, announced while the recording runs.
        self.watch = RecordingWatch(self.notifier)
        self.record.bridge.phase.connect(self.watch_phase)
        self.record.bridge.health.connect(self.watch.health)
        self.saved_notified = set()
        self.record.saved.connect(self.notify_saved)
        self.record.recorded.connect(self.notify_recorded)
        self.edit.signals.exported.connect(self.notify_exported)
        self.queue.set_converter(self.convert)
        self.queue.batch_finished.connect(self.notify_batch)
        self.diagnostics = QToolButton()
        self.diagnostics.setText("Diagnostics")
        self.diagnostics.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self.diagnostics)
        menu.addAction("Copy technical details", self.copy_technical_details)
        menu.addAction("Export diagnostic report…", self.export_report)
        menu.addAction("Open log folder", lambda: QDesktopServices.openUrl(
            QUrl.fromLocalFile(str(diagnostics_logs.log_dir()))))
        self.diagnostics.setMenu(menu)
        tabs.setCornerWidget(self.diagnostics, Qt.Corner.TopRightCorner)
        self.setCentralWidget(tabs)
        self.setMinimumSize(900, 560)
        # Open large enough for every tab to show whole where the screen allows it.
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry().size() if screen is not None else None
        self.resize(min(1320, available.width()) if available else 1320,
                    min(840, available.height() - 40) if available else 840)
        app_settings.install(self, store)

    def selected_sessions(self):
        """Session folders worth including in a report: the last recording and the Library selection."""
        folders = []
        if self.record.output and self.record.output.exists():
            folders.append(self.record.output)
        item = self.library.list.currentItem()
        if item and Path(item.data(Qt.ItemDataRole.UserRole)) not in folders:
            folders.append(Path(item.data(Qt.ItemDataRole.UserRole)))
        return folders

    def copy_technical_details(self):
        QApplication.clipboard().setText(self.record.technical_details())

    def export_report(self, destination=None):
        """Save the diagnostic zip. Returns its path, or None if the dialog was cancelled or saving failed."""
        if not destination:
            suggested = Path.home() / f"capture-diagnostics-{datetime.now():%Y%m%d-%H%M%S}.zip"
            destination, _ = QFileDialog.getSaveFileName(self, "Export diagnostic report", str(suggested),
                                                         "Zip archive (*.zip)")
            if not destination:
                return None
        try:
            saved = export_diagnostic_report(destination, self.selected_sessions())
        except OSError as error:
            log.error("Diagnostic report could not be saved: %s", error)
            QMessageBox.warning(self, "Diagnostic report", f"The report could not be saved.\n\n{error}")
            return None
        log.info("Diagnostic report saved: %s", saved)
        return saved

    def show_crash(self, report, path):
        """An unexpected error happened somewhere. Say so plainly; recording is not stopped by this."""
        if self.crash_dialog is not None:
            return  # One dialog at a time; every report is still saved and logged.
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Critical)
        box.setWindowTitle("Capture ran into a problem")
        text = "Something unexpected went wrong inside Capture."
        if self.record.busy():
            text += " The recording is still running; let it finish or press Stop."
        box.setText(text)
        box.setInformativeText(f"A report was saved to:\n{path}" if path else "The report could not be saved to disk.")
        box.setDetailedText(report)
        copy = box.addButton("Copy technical details", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Close)
        copy.clicked.disconnect()  # Copying must not close the dialog.
        copy.clicked.connect(lambda: QApplication.clipboard().setText(report + "\n" + self.record.technical_details()))
        box.finished.connect(lambda *_: setattr(self, "crash_dialog", None))
        box.setModal(False)
        self.crash_dialog = box
        box.show()

    def interruption_detail(self, folder):
        """Why this recording (not whichever finished last) ended by itself, or an empty string."""
        report = read_json(Path(folder) / "report.json", None)
        if not isinstance(report, dict):  # No report on disk: only the recording just ended can say why.
            output = getattr(self.record, "output", None)
            report = (getattr(self.record, "last_report", None) or {}) if output and Path(output) == Path(folder) else {}
        causes = (report.get("reliability") or {}).get("failure_causes") or []
        return str(causes[0].get("message") or "") if causes and isinstance(causes[0], dict) else ""

    def notify_saved(self, folder):
        """The tape has stopped and its file is finished: say so now, not when the check ends."""
        try:
            interrupted = load_session(folder).state.recording is RecordingState.INTERRUPTED
        except Exception:  # noqa: BLE001 - a damaged session file must not lose the notification
            interrupted = False
        self.saved_notified.add(str(folder))
        self.watch.finished(interrupted, None, tape=Path(folder).name,
                            detail=self.interruption_detail(folder) or None)

    def notify_recorded(self, folder, passed):
        """A recording's check has ended (or it never started): tell the person, who may be in another room."""
        if str(folder) in self.saved_notified:  # The finish was announced at the save; only the check is news.
            self.saved_notified.discard(str(folder))
            self.notifier.notify(Event.VERIFICATION_COMPLETED if passed else Event.VERIFICATION_FAILED,
                                 tape=Path(folder).name)
            return
        if not self.record.has_master(folder):
            self.watch.finished(True, None, tape=Path(folder).name, detail="The recording did not start.")
            return
        try:
            interrupted = load_session(folder).state.recording is RecordingState.INTERRUPTED
        except Exception:  # noqa: BLE001 - a damaged session file must not lose the notification
            interrupted = False
        self.watch.finished(interrupted, passed, tape=Path(folder).name,
                            detail=self.interruption_detail(folder) or None)

    def watch_phase(self, phase):
        if phase == "recording":
            output = getattr(self.record, "output", None)
            self.watch.reset(Path(output).name if output else None)

    def apply_notification_settings(self, raw):
        """Use new notification preferences (the dict ``NotificationSettings.from_dict`` reads) from now on."""
        self.notifier.settings = NotificationSettings.from_dict(raw)

    def notify_batch(self, kind, done, failed):
        """The Queue tab finished backing up or converting a stack of tapes."""
        tapes = f"{done} tape{'s' if done != 1 else ''}"
        if kind == "backup":
            if failed:
                self.notifier.notify(Event.BACKUP_FAILED, detail=f"{failed} not backed up, {done} backed up and "
                                     "verified. The Queue tab shows which and why.")
            elif done:
                self.notifier.notify(Event.BACKUP_COMPLETED, detail=f"{tapes} backed up and verified.")
        elif done:
            text = f"Viewing copies finished for {tapes}." + (f" {failed} failed." if failed else "")
            self.notifier.notify(Event.CONVERSION_COMPLETED, detail=text)

    def notify_exported(self, folder, results):
        done = [result.name for result in results if result.ok]
        if done:
            self.notifier.notify(Event.CONVERSION_COMPLETED, tape=Path(folder).name,
                                 detail="Exported and verified: " + ", ".join(done))

    def open_in_edit(self, tabs, path):
        if self.record.busy() and self.record.output and Path(path) == Path(self.record.output):
            QMessageBox.information(self, "Recording in progress",
                                    "This tape is still being recorded. Edit it once the recording has finished.")
            return
        tabs.setCurrentWidget(self.edit)
        self.edit.open_session(Path(path))

    def continue_from_library(self, tabs):
        """Take the selected interrupted recording to the Record tab, ready to continue as a new part."""
        path = self.library.selected()
        if not path:
            QMessageBox.information(self, "Continue tape", "Select the interrupted recording first.")
            return
        problem = self.record.offer_continuation(path)
        if problem:
            QMessageBox.information(self, "Continue tape", problem)
            return
        tabs.setCurrentWidget(self.record)

    def open_in_convert(self, tabs):
        item = self.library.list.currentItem()
        if item:
            self.convert.set_source(Path(item.data(Qt.ItemDataRole.UserRole)) / "master.mkv")
            tabs.setCurrentWidget(self.convert)

    def govern_conversions(self):
        """Pause the conversion queue while a recording is under strain; resume what was paused here."""
        recording = self.record.state in ("starting", "recording", "stopping")
        decision = self.conversion_governor.decide(
            time.monotonic(), recording, self.record.last_health if recording else None)
        change = self.conversion_switch.apply(decision)
        if change == "paused":
            log.warning("Conversions paused to protect the recording: %s", "; ".join(decision.reasons))
            self.convert.queue_status.setText(
                "Paused to protect the recording: " + "; ".join(decision.reasons) + ".")
        elif change == "resumed":
            log.info("Conversions resumed: the recording is steady again")

    def closeEvent(self, event):
        if self.convert.busy() and QMessageBox.question(
                self, "Conversion running", "Stop the conversion queue and close?") != QMessageBox.StandardButton.Yes:
            event.ignore()
            return
        if self.record.busy():
            QMessageBox.information(self, "Recording in progress",
                                    "Stop the recording and wait for the file to be finished before closing.")
            event.ignore()
            return
        if self.edit.busy() and QMessageBox.question(
                self, "Export running", "Stop the export and close?") != QMessageBox.StandardButton.Yes:
            event.ignore()
            return
        if self.edit.has_unsaved_edits() and QMessageBox.question(
                self, "Unsaved edits", "Close without saving the edits? The recording itself is not affected."
        ) != QMessageBox.StandardButton.Yes:
            event.ignore()
            return
        self.record.shutdown()
        self.convert.shutdown()
        self.edit.shutdown()
        self.queue.shutdown()
        self.library.shutdown()
        self.calibrate.shutdown()
        app_settings.save_window(self)
        event.accept()


THEME = """
* { font-size: 13px; }
QMainWindow, QWidget { background: #17181b; color: #e6e6e6; }
QTabWidget::pane { border: none; border-top: 1px solid #2a2c31; }
QTabBar::tab { background: transparent; color: #9a9ca3; padding: 10px 22px; border: none;
               border-bottom: 2px solid transparent; font-size: 14px; }
QTabBar::tab:selected { color: #ffffff; border-bottom: 2px solid #e53935; }
QTabBar::tab:hover:!selected { color: #d0d0d0; }
QGroupBox { background: #202226; border: 1px solid #2a2c31; border-radius: 10px; margin-top: 22px;
            padding: 12px 10px 10px 10px; font-weight: 600; }
QGroupBox::title { subcontrol-origin: margin; left: 4px; top: 2px; color: #9a9ca3; }
QGroupBox QWidget { background: transparent; }
QLineEdit, QComboBox, QSpinBox { background: #2a2c31; border: 1px solid #34363c; border-radius: 6px;
                                 padding: 5px 8px; min-height: 20px; selection-background-color: #e53935; }
QLineEdit:focus, QComboBox:focus, QSpinBox:focus { border: 1px solid #e53935; }
QComboBox::drop-down { border: none; width: 24px; }
QComboBox::down-arrow { image: url(ASSETS/chevron-down.svg); width: 12px; height: 12px; }
QSpinBox { padding-right: 4px; }
QSpinBox::up-button, QSpinBox::down-button { width: 0; border: none; }
QComboBox QAbstractItemView { background: #2a2c31; border: 1px solid #34363c; selection-background-color: #3a3d44; }
QPushButton { background: #2f3238; border: 1px solid #3a3d44; border-radius: 6px; padding: 7px 14px; }
QPushButton:hover { background: #383b42; }
QPushButton:pressed { background: #26282d; }
QPushButton:disabled { color: #6b6d73; }
QPushButton#primary { background: #d32f2f; border: none; color: white; font-weight: 600; }
QPushButton#primary:hover { background: #c62828; }
QListWidget { background: #202226; border: 1px solid #2a2c31; border-radius: 8px; padding: 4px; }
QListWidget::item { padding: 8px; border-radius: 6px; }
QListWidget::item:selected { background: #3a3d44; color: white; }
QListWidget::item:hover:!selected { background: #282a2f; }
QProgressBar { background: #2a2c31; border: none; border-radius: 5px; height: 10px; text-align: center;
               color: transparent; }
QProgressBar::chunk { background: #e53935; border-radius: 5px; }
QSlider::groove:horizontal { height: 4px; background: #34363c; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #e53935; border-radius: 2px; }
QSlider::handle:horizontal { background: #ffffff; width: 14px; height: 14px; margin: -5px 0; border-radius: 7px; }
QCheckBox::indicator { width: 16px; height: 16px; border-radius: 4px; border: 1px solid #4a4d55; background: #2a2c31; }
QCheckBox::indicator:checked { background: #e53935; border: 1px solid #e53935; image: url(ASSETS/check.svg); }
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: #3a3d44; border-radius: 4px; min-height: 30px; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QScrollBar::handle:horizontal { background: #3a3d44; border-radius: 4px; min-width: 30px; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; width: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QToolTip { background: #2a2c31; color: #e6e6e6; border: 1px solid #3a3d44; }
QLabel#stat { font-family: monospace; color: #ffffff; }
QDoubleSpinBox { background: #2a2c31; border: 1px solid #34363c; border-radius: 6px; padding: 5px 8px;
                 min-height: 20px; selection-background-color: #e53935; }
QDoubleSpinBox:focus { border: 1px solid #e53935; }
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button { width: 0; border: none; }
QPushButton:focus, QCheckBox:focus, QListWidget:focus, QToolButton:focus { outline: none; border: 1px solid #e53935; }
QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }
QLabel#settingsHeading, QLabel#setupHeadline { font-size: 16px; font-weight: 600; color: #ffffff; padding: 4px 0; }
QLabel#hint { color: #a9abb2; font-size: 12px; }
QLabel#settingsMessage { background: #202226; border: 1px solid #3a3d44; border-radius: 6px; padding: 8px; }
QLabel#settingsMessage[error="true"] { border: 1px solid #ef5350; color: #ffb4b0; }
QFrame#setupRow { background: #202226; border: 1px solid #2a2c31; border-radius: 8px; }
QFrame#setupRow QLabel { background: transparent; }
"""


def theme():
    return THEME.replace("ASSETS", RESOURCES.as_posix())


def bring_forward(window):
    """Show the window that is already open when Capture is started a second time."""
    window.setWindowState(window.windowState() & ~Qt.WindowState.WindowMinimized)
    window.show()
    window.raise_()
    window.activateWindow()
    QApplication.alert(window)  # Where the desktop will not raise a window, its taskbar entry asks for attention.


def main():
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Capture")
    app.setDesktopFileName("io.github.bigbenkenobi.Capture")  # matches the installed launcher and icon
    diagnostics_logs.configure_logging()
    diagnostics_logs.log_startup()
    store = SettingsStore.load()
    if store.get("appearance.theme") == "dark":
        app.setStyle("Fusion")
        app.setStyleSheet(theme())
    instance = SingleInstance()
    if not instance.acquire():
        instance.ask_first_window()
        log.info("Capture is already open; this start ends here")
        QMessageBox.information(None, "Capture", ALREADY_OPEN)
        return 0
    window = MainWindow(store=store)
    diagnostics_logs.install_exception_hooks(window.crash_notifier.crashed.emit)
    window.show()
    instance.listen(lambda: bring_forward(window))
    app_settings.first_run(window)
    try:
        return app.exec()
    finally:
        instance.release()
        log.info("Capture closed")


if __name__ == "__main__":
    sys.exit(main())
