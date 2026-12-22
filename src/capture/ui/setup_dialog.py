"""The first-run setup window (plan section 6.2).

Shows each check from ``capture.firstrun.checks`` as it completes, in plain language, with
what to do about anything that is not ready. The checks run on a worker thread so the
window stays responsive, and nothing on the system is changed. The optional test recording
is only made when the person asks for it.

Each result shows its status as a word as well as a colour, so it does not rely on colour
alone, and every row is readable by a screen reader.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..firstrun import checks
from ..firstrun.checks import OK, PENDING, PROBLEM, WARNING, CheckResult
from ..settings.store import SettingsStore

STATUS_WORDS = {OK: "Ready", WARNING: "Note", PROBLEM: "Needs fixing", PENDING: "Waiting"}
STATUS_COLOURS = {OK: "#66bb6a", WARNING: "#ffa726", PROBLEM: "#ef5350", PENDING: "#9a9ca3"}

Runner = Callable[..., list[CheckResult]]


class _Signals(QObject):
    result = Signal(object)
    finished = Signal(object)


class ResultRow(QFrame):
    def __init__(self, result: CheckResult) -> None:
        super().__init__()
        self.result = result
        self.setObjectName("setupRow")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        word = STATUS_WORDS[result.status]
        self.status = QLabel(word)
        self.status.setFixedWidth(110)
        self.status.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.status.setStyleSheet(f"color: {STATUS_COLOURS[result.status]}; font-weight: 600;")
        text = f"<b>{_escape(result.title)}</b><br>{_escape(result.summary)}"
        if result.action and result.status != OK:
            text += f"<br><br><b>What to do:</b> {_escape(result.action)}"
        self.text = QLabel(text)
        self.text.setTextFormat(Qt.TextFormat.RichText)
        self.text.setWordWrap(True)
        self.text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row = QHBoxLayout(self)
        row.addWidget(self.status)
        row.addWidget(self.text, 1)
        spoken = f"{word}. {result.title}. {result.summary}"
        if result.action and result.status != OK:
            spoken += f" What to do: {result.action}"
        self.setAccessibleName(spoken)
        self.text.setAccessibleName(spoken)


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class SetupDialog(QDialog):
    """``store`` remembers that setup was completed; ``runner`` is replaceable in tests."""

    def __init__(
        self,
        store: SettingsStore,
        parent: QWidget | None = None,
        *,
        folder: str | Path | None = None,
        runner: Runner | None = None,
        autostart: bool = True,
    ) -> None:
        super().__init__(parent)
        self.store = store
        self.folder = Path(folder) if folder else store.capture_folder()
        self.runner = runner or checks.run_checks
        self.results: list[CheckResult] = []
        self.running = False
        self._thread: threading.Thread | None = None
        self._signals = _Signals()
        self._signals.result.connect(self._add_result)
        self._signals.finished.connect(self._finished)

        self.setWindowTitle("Set up Capture")
        self.resize(760, 620)

        intro = QLabel(
            "Capture checks that this computer is ready to record. Nothing on your system is changed, "
            "and you can run these checks again at any time from the Diagnostics menu."
        )
        intro.setWordWrap(True)
        self.headline = QLabel("Checking…")
        self.headline.setObjectName("setupHeadline")
        self.headline.setWordWrap(True)
        self.headline.setAccessibleName("Setup result")
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setAccessibleName("Checks in progress")

        self.rows = QVBoxLayout()
        self.rows.setSpacing(8)
        self.rows.addStretch(1)
        holder = QWidget()
        holder.setLayout(self.rows)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(holder)

        self.again = QPushButton("Check again")
        self.again.clicked.connect(lambda: self.start())
        self.test = QPushButton("Make a test recording")
        self.test.setToolTip(
            "Records ten seconds with the real recorder and checks the result. "
            "The test files are removed again when it passes."
        )
        self.test.clicked.connect(lambda: self.start(with_test_recording=True))
        self.copy = QPushButton("Copy technical details")
        self.copy.clicked.connect(self.copy_details)
        self.done_button = QPushButton("Continue")
        self.done_button.setObjectName("primary")
        self.done_button.setDefault(True)
        self.done_button.clicked.connect(self.finish)

        buttons = QHBoxLayout()
        for button in (self.again, self.test, self.copy):
            buttons.addWidget(button)
        buttons.addStretch(1)
        buttons.addWidget(self.done_button)

        layout = QVBoxLayout(self)
        layout.addWidget(intro)
        layout.addWidget(self.headline)
        layout.addWidget(self.progress)
        layout.addWidget(scroll, 1)
        layout.addLayout(buttons)

        if autostart:
            self.start()

    # ------------------------------------------------------------------ running

    def start(self, with_test_recording: bool = False) -> None:
        if self.running:
            return
        self.running = True
        self.results = []
        while self.rows.count() > 1:
            item = self.rows.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self.headline.setText("Making a ten-second test recording…" if with_test_recording else "Checking…")
        self.progress.show()
        for button in (self.again, self.test):
            button.setEnabled(False)
        signals, runner, folder = self._signals, self.runner, self.folder

        def work() -> None:
            try:
                results = runner(folder, with_test_recording=with_test_recording, progress=signals.result.emit)
            except Exception as error:  # the runner is built not to raise; never leave the window stuck
                results = [
                    CheckResult(
                        "internal",
                        "Setup check",
                        WARNING,
                        "The checks could not be completed.",
                        details=f"{type(error).__name__}: {error}",
                    )
                ]
                signals.result.emit(results[0])
            signals.finished.emit(results)

        self._thread = threading.Thread(target=work, name="capture-setup-checks", daemon=True)
        self._thread.start()

    def _add_result(self, result: CheckResult) -> None:
        self.rows.insertWidget(self.rows.count() - 1, ResultRow(result))

    def _finished(self, results: list[CheckResult]) -> None:
        self.results = list(results)
        self.running = False
        self.progress.hide()
        for button in (self.again, self.test):
            button.setEnabled(True)
        status = checks.overall(self.results)
        if status == PROBLEM:
            count = sum(1 for result in self.results if result.status == PROBLEM)
            things = "1 thing below needs fixing" if count == 1 else f"{count} things below need fixing"
            self.headline.setText(f"Capture is not ready to record yet. {things}; each one says what to do.")
            self.done_button.setText("Continue anyway")
        elif not checks.ready_to_record(self.results):
            self.headline.setText("The software is ready. Connect the capture device to finish setting up.")
            self.done_button.setText("Continue")
        else:
            notes = " The notes below are optional." if status == WARNING else ""
            self.headline.setText(f"Capture is ready to record.{notes}")
            self.done_button.setText("Start using Capture")

    def wait(self, timeout: float = 30.0) -> None:
        """For tests and shutdown: let a running check finish."""
        if self._thread is not None:
            self._thread.join(timeout)
        QApplication.processEvents()

    # ------------------------------------------------------------------ actions

    def technical_details(self) -> str:
        return f"Capture {__version__} setup check, recording folder {self.folder}\n\n" + checks.format_text(
            self.results, technical=True
        )

    def copy_details(self) -> None:
        QApplication.clipboard().setText(self.technical_details())

    def finish(self) -> None:
        """Remember that setup has been seen for this version, so it is not shown at every start."""
        if not self.running:
            try:
                self.store.set("setup.completed_version", __version__)
                self.store.save()
            except OSError:
                pass  # not being able to remember is no reason to block the app
        self.accept()

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(0.1)
        super().closeEvent(event)


def setup_needed(store: SettingsStore) -> bool:
    """True the first time a given person starts Capture."""
    return store.get("setup.completed_version") is None
