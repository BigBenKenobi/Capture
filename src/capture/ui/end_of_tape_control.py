"""End-of-tape controls for the Record tab.

Watches the live preview picture while recording, reports a possible end of tape, and in
automatic mode counts down to a stop that the operator can cancel. The decisions are made
by ``capture.calibration.end_of_tape.EndOfTapeMonitor``; this widget only feeds it and shows
what it says. It never stops anything itself: it emits ``stop_requested`` and the Record tab
performs the normal graceful stop, so blank sections stay in the master exactly as captured.

Fixed-duration recording is the Record tab's existing "Stop after" timer.
"""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QPushButton, QSpinBox, QVBoxLayout, QWidget

from ..calibration import end_of_tape
from ..events import MONITOR_FILE, EventLog, session_file

log = logging.getLogger("capture.calibration")

MODES = [("Monitor only", "monitor"), ("Stop automatically", "auto_stop")]
STRIP = 8  # Rows at the bottom of the preview that carry its timing tags, not picture.
SNOW_CARRY_OVER = 0.3  # Static: two frames a second apart correlate about 0; a noisy picture, well above.


def _luma(pixels: bytes, width: int, height: int):
    import numpy as np

    frame = np.frombuffer(pixels, dtype=np.uint8)
    if len(frame) != width * height * 3:
        return None
    frame = frame.reshape(height, width, 3)[: height - STRIP].astype(np.float32)
    return 16 + 0.257 * frame[..., 0] + 0.504 * frame[..., 1] + 0.098 * frame[..., 2]  # BT.601, video range.


def picture_condition(pixels: bytes, width: int, height: int, previous: bytes | None = None) -> str:
    """Classify one RGB preview frame as normal, blank, blue or static (snow).

    Static is only named when ``previous`` (the frame judged before this one) is given and the
    two frames have nothing in common: a real picture, however noisy, carries over from one
    frame to the next, and static does not.
    """
    import numpy as np

    luma = _luma(pixels, width, height)
    if luma is None:
        return end_of_tape.NORMAL
    frame = np.frombuffer(pixels, dtype=np.uint8).reshape(height, width, 3)[: height - STRIP].astype(np.float32)
    red, green, blue = frame[..., 0], frame[..., 1], frame[..., 2]
    chroma_blue = 128 - 0.148 * red - 0.291 * green + 0.439 * blue
    chroma_red = 128 + 0.439 * red - 0.368 * green - 0.071 * blue
    spread = float(luma.std())
    roughness = 0.0
    before = _luma(previous, width, height) if previous is not None and previous is not pixels else None
    if spread > 0 and before is not None and float(before.std()) > 0:
        carried_over = float(np.corrcoef(luma.ravel(), before.ravel())[0, 1])
        if carried_over < SNOW_CARRY_OVER:
            across = float(np.abs(np.diff(luma, axis=1)).mean())
            down = float(np.abs(np.diff(luma, axis=0)).mean())
            roughness = min(across, down) / spread
    return end_of_tape.classify_picture(
        float(luma.mean()),
        float(chroma_blue.mean()),
        float(chroma_red.mean()),
        spread,
        max(float(chroma_blue.std()), float(chroma_red.std())),
        roughness,
    )


class EndOfTapeControl(QWidget):
    stop_requested = Signal()

    def __init__(self, settings=None, frame_size=(320, 240)):
        super().__init__()
        self.settings = settings
        self.frame_size = frame_size
        self.monitor = None
        self.condition = end_of_tape.NORMAL
        self.frame_seen = False
        self.judged = None
        self.latest = b""
        self.mode = QComboBox()
        for label, value in MODES:
            self.mode.addItem(label, value)
        self.mode.setToolTip(
            "Monitor only reports a possible end of tape and keeps recording.\n"
            "Stop automatically counts down and stops unless you cancel or the picture returns.\n"
            "For a fixed length, use “Stop after” above."
        )
        # Size the list for its longest entry, so neither entry is ever cut short.
        self.mode.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.after = QSpinBox()
        self.after.setRange(1, 30)
        self.after.setSuffix(" min blank")
        self.after.setToolTip("How long the picture must stay blank, blue, static or lost before it counts")
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setVisible(False)
        self.cancel = QPushButton("Keep recording")
        self.cancel.setToolTip("Cancel the automatic stop for this blank stretch")
        self.cancel.setVisible(False)
        self.cancel.clicked.connect(self.cancel_stop)
        if settings is not None:
            self.mode.setCurrentIndex(max(0, self.mode.findData(settings.value("end_of_tape/mode", "monitor"))))
            self.after.setValue(int(settings.value("end_of_tape/minutes", 2)))
        else:
            self.after.setValue(2)
        self.mode.currentIndexChanged.connect(self.remember)
        self.after.valueChanged.connect(self.remember)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.mode, 1)
        row.addWidget(self.after)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(row)
        layout.addWidget(self.status)
        layout.addWidget(self.cancel)

    def remember(self):
        if self.settings is not None:
            self.settings.setValue("end_of_tape/mode", self.mode.currentData())
            self.settings.setValue("end_of_tape/minutes", self.after.value())

    def monitor_settings(self) -> end_of_tape.EndOfTapeSettings:
        delay = float(self.settings.value("end_of_tape/stop_delay_seconds", 60)) if self.settings is not None else 60.0
        return end_of_tape.EndOfTapeSettings(
            mode=self.mode.currentData(), detect_after_seconds=self.after.value() * 60.0, stop_delay_seconds=delay
        )

    # -- driven by the Record tab

    def start(self):
        """A recording has started."""
        self.monitor = end_of_tape.EndOfTapeMonitor(self.monitor_settings())
        self.condition = end_of_tape.NORMAL
        self.frame_seen = False
        self.judged = None
        self.mode.setEnabled(False)
        self.after.setEnabled(False)
        self.show_status(None)

    def feed_frame(self, pixels):
        """A preview frame arrived. Only the latest one matters; it is judged at the next tick."""
        if self.monitor is not None:
            self.latest = pixels
            self.frame_seen = True

    def tick(self, elapsed: float):
        """Called about once a second with the recording's elapsed time."""
        if self.monitor is None or self.monitor.stopped:
            return
        if self.frame_seen:
            try:
                self.condition = picture_condition(self.latest, *self.frame_size, previous=self.judged)
                self.judged = self.latest
            except Exception:  # noqa: BLE001 - monitoring must never disturb a recording.
                log.exception("End-of-tape picture check failed")
                self.condition = end_of_tape.NORMAL
            self.frame_seen = False
        # No new preview frame says nothing about the tape (the preview may simply be behind),
        # so the last known condition stands.
        status = self.monitor.update(float(elapsed), self.condition)
        self.show_status(status)
        if status.stop_requested:
            log.info("End-of-tape monitor requested a stop at %.0f s", elapsed)
            self.stop_requested.emit()

    def show_status(self, status):
        visible = status is not None and status.state in ("suspected", "countdown", "stopping")
        self.status.setVisible(visible)
        self.cancel.setVisible(status is not None and status.state == "countdown")
        if visible:
            colour = "#ffa726" if status.state != "stopping" else "#ef5350"
            self.status.setText(f"<span style='color:{colour}'>{status.message}</span>")

    def cancel_stop(self):
        if self.monitor is not None and self.monitor.cancel():
            self.cancel.setVisible(False)
            self.status.setText(
                "<span style='color:#ffa726'>Automatic stop cancelled. Recording continues through this blank "
                "stretch.</span>"
            )

    def stopped(self) -> bool:
        """Whether the monitor's countdown ended this recording."""
        return self.monitor is not None and self.monitor.stopped

    def finish(self, session=None) -> Path | None:
        """The recording ended. Save the decision log with the session and reset."""
        monitor, self.monitor = self.monitor, None
        self.mode.setEnabled(True)
        self.after.setEnabled(True)
        self.cancel.setVisible(False)
        self.status.setVisible(False)
        if monitor is None or session is None or not Path(session).is_dir():
            return None
        events = EventLog(events=monitor.events())  # Capture-clock times: approximate until tied to the master.
        events.extra["end_of_tape"] = monitor.to_dict()
        path = session_file(session, MONITOR_FILE)
        try:
            events.save(path)
        except OSError:
            log.exception("The end-of-tape log could not be saved")
            return None
        return path
