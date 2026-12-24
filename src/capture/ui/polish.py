"""Interface polish for the main window (plan section 6.3).

Adds, without changing how recording works: an About box, a link to the user guide,
keyboard shortcuts, tooltips, names for screen readers and a full-screen preview. Kept in
one module so the window itself needs a single call, ``polish.apply(window)``.
"""

from __future__ import annotations

from PySide6.QtCore import QRect, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QTabWidget, QVBoxLayout, QWidget

from .. import __version__

GUIDE_URL = "https://github.com/BigBenKenobi/Capture/blob/main/docs/guide/README.md"
SOURCE_URL = "https://github.com/BigBenKenobi/Capture"

# (keys, what it does), shown in the About box and the user guide.
SHORTCUTS = [
    ("Ctrl+R", "Start recording (stopping is deliberately left to the Stop button)"),
    ("F11", "Show the preview full screen; Esc or F11 returns"),
    ("Ctrl+1 to Ctrl+9", "Switch to a tab"),
    ("Ctrl+,", "Open Settings"),
    ("F1", "Open the user guide"),
    ("Ctrl+Q", "Close Capture (refused while a recording is running)"),
]

RECORD_HELP = {
    "tape": ("Tape name", "Names the recording's folder. Use what is written on the tape."),
    "folder": ("Recording folder", "Where recordings are saved. Each recording gets its own new folder."),
    "stop_after": ("Stop after", "Stop automatically after this long, or record until you press Stop."),
    "custom": ("Custom recording length in minutes", "How long to record before stopping automatically."),
    "source": ("Source", ""),
    "input": ("Video input", "Which input of the capture device the player is connected to."),
    "field": (
        "Preview field order",
        "How the preview is deinterlaced. This changes the preview only; the master keeps its original fields.",
    ),
    "view": ("Live preview", "The picture arriving from the capture device. Press F11 for full screen."),
    "meter": ("Sound levels, left and right", "Red at the top means the sound is clipping."),
    "signal_light": ("Recording indicator", ""),
    "device_label": ("Capture device", ""),
    "alerts": ("Recording warnings", ""),
    "result": ("Recording result", ""),
}


# ---------------------------------------------------------------------- contrast


def _channel(value: int) -> float:
    scaled = value / 255
    return scaled / 12.92 if scaled <= 0.03928 else ((scaled + 0.055) / 1.055) ** 2.4


def luminance(colour: str) -> float:
    colour = colour.lstrip("#")
    red, green, blue = (int(colour[index : index + 2], 16) for index in (0, 2, 4))
    return 0.2126 * _channel(red) + 0.7152 * _channel(green) + 0.0722 * _channel(blue)


def contrast_ratio(foreground: str, background: str) -> float:
    """WCAG 2 contrast ratio between two ``#rrggbb`` colours (1 to 21)."""
    lighter, darker = sorted((luminance(foreground), luminance(background)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


# ---------------------------------------------------------------------- About


class AboutDialog(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("About Capture")
        keys = "".join(f"<tr><td><b>{keys}</b>&nbsp;&nbsp;</td><td>{what}</td></tr>" for keys, what in SHORTCUTS)
        self.text = QLabel(
            f"<h2>Capture {__version__}</h2>"
            "<p>Analogue video digitisation, preservation and tape management.</p>"
            "<p>Capture is free software: you can redistribute it and/or modify it under the terms of the "
            "GNU General Public License as published by the Free Software Foundation, either version 3 of "
            "the License, or (at your option) any later version. It is distributed in the hope that it will "
            "be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or "
            "FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.</p>"
            f"<p>Source code and licence: <a href='{SOURCE_URL}'>{SOURCE_URL}</a></p>"
            "<p>This program uses Qt and PySide6 (Qt for Python) under the GNU Lesser General Public "
            "License version 3, and runs FFmpeg, v4l-utils and alsa-utils as separate programs. "
            "They are installed separately and can be replaced freely.</p>"
            f"<p><a href='{GUIDE_URL}'>User guide</a></p>"
            f"<h3>Keyboard shortcuts</h3><table>{keys}</table>"
        )
        self.text.setTextFormat(Qt.TextFormat.RichText)
        self.text.setWordWrap(True)
        self.text.setOpenExternalLinks(True)
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.text.setMinimumWidth(520)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout = QVBoxLayout(self)
        layout.addWidget(self.text)
        layout.addWidget(buttons)


# ---------------------------------------------------------------------- full-screen preview


class FullScreenPreview(QWidget):
    """Mirrors the Record tab's preview picture on the whole screen.

    It only repaints the picture the preview already has, when that picture changes, so it
    adds nothing to the capture path. Esc, F11, a double click or closing it returns.
    """

    def __init__(self, view) -> None:
        super().__init__()
        self.view = view
        self.setWindowTitle("Capture preview")
        self.setAccessibleName("Full-screen preview")
        self.setCursor(Qt.CursorShape.BlankCursor)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update)
        changed = getattr(view, "changed", None)
        if changed is not None:
            # Repaint with each new picture. Polling on a timer of its own drifts against
            # the preview and now and then shows a picture twice or skips one.
            changed.connect(self.update)
        self.timer.start(40 if changed is None else 500)

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.black)
        image = getattr(self.view, "image", None)
        if image is None:
            painter.setPen(Qt.GlobalColor.gray)
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "No picture\n\nPress Esc to return")
            return
        width = min(self.width(), int(self.height() * 4 / 3))
        height = int(width * 3 / 4)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawImage(
            QRect((self.width() - width) // 2, (self.height() - height) // 2, width, height),
            image,
            QRect(0, 0, image.width(), image.height() - 8),  # hide the preview's timing strip
        )

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Escape, Qt.Key.Key_F11):
            self.close()
        else:
            super().keyPressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        self.close()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.timer.stop()
        super().closeEvent(event)


def toggle_fullscreen_preview(window) -> FullScreenPreview | None:
    existing = getattr(window, "fullscreen_preview", None)
    if existing is not None and existing.isVisible():
        existing.close()
        window.fullscreen_preview = None
        return None
    preview = FullScreenPreview(window.record.view)
    window.fullscreen_preview = preview
    preview.showFullScreen()
    return preview


# ---------------------------------------------------------------------- applying


def open_about(window) -> AboutDialog:
    dialog = AboutDialog(window)
    window.about_dialog = dialog
    dialog.show()
    return dialog


def open_guide() -> None:
    QDesktopServices.openUrl(QUrl(GUIDE_URL))


def start_recording(window) -> bool:
    """Ctrl+R: start only. A shortcut that could also stop a recording is too easy to hit."""
    record = window.record
    tabs = window.centralWidget()
    if record.state != "idle" or not record.button.isEnabled():
        return False
    if isinstance(tabs, QTabWidget):
        tabs.setCurrentWidget(record)
    record.toggle()
    return True


def label_for_screen_readers(window) -> None:
    record = window.record
    for name, (spoken, tip) in RECORD_HELP.items():
        widget = getattr(record, name, None)
        if widget is None:
            continue
        widget.setAccessibleName(spoken)
        if tip and not widget.toolTip():
            widget.setToolTip(tip)
        if tip:
            widget.setAccessibleDescription(tip)
    record.button.setAccessibleName("Record or stop")
    record.button.setAccessibleDescription(
        "Starts a recording. While recording, stops it and checks the result. Ctrl+R starts a recording."
    )
    if not record.button.toolTip():
        record.button.setToolTip("Start recording (Ctrl+R). While recording, this button stops it.")
    titles = {"state": "State", "elapsed": "Elapsed time", "remaining": "Stops in", "size": "Master size"}
    titles |= {"disk": "Disk free", "room": "Room for", "av": "Sound and picture on disk", "frames": "Frames"}
    titles |= {"missing": "Missing frames", "fps": "Frame rate", "drift": "Audio clock", "device": "Device"}
    for key, label in getattr(record, "stats", {}).items():
        label.setAccessibleName(titles.get(key, key))
    library = getattr(window, "library", None)
    if library is not None and hasattr(library, "list"):
        library.list.setAccessibleName("Recordings")
        library.list.setAccessibleDescription("Each recording with its date, size and states.")
    diagnostics = getattr(window, "diagnostics", None)
    if diagnostics is not None:
        diagnostics.setAccessibleName("Diagnostics and help menu")


def apply(window) -> None:
    """Add the polish to a built main window. Safe to call once per window."""
    label_for_screen_readers(window)
    tabs = window.centralWidget()
    shortcuts = []

    def bind(keys: str, action) -> None:
        shortcut = QShortcut(QKeySequence(keys), window)
        shortcut.activated.connect(action)
        shortcuts.append(shortcut)

    bind("Ctrl+R", lambda: start_recording(window))
    bind("F11", lambda: toggle_fullscreen_preview(window))
    bind("F1", open_guide)
    bind("Ctrl+Q", window.close)
    if isinstance(tabs, QTabWidget):
        tabs.setAccessibleName("Capture sections")
        for index in range(min(tabs.count(), 9)):
            bind(f"Ctrl+{index + 1}", lambda index=index: tabs.setCurrentIndex(index))
            tabs.setTabToolTip(index, f"{tabs.tabText(index)} (Ctrl+{index + 1})")
    window.polish_shortcuts = shortcuts

    diagnostics = getattr(window, "diagnostics", None)
    if diagnostics is not None and diagnostics.menu() is not None:
        menu = diagnostics.menu()
        menu.addSeparator()
        menu.addAction("User guide", open_guide)
        menu.addAction("About Capture", lambda: open_about(window))
