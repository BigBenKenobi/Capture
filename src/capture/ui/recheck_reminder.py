"""The Library's reminder that stored recordings are due to be checked again.

A quiet row above the check and back-up controls. It appears when one or more recordings
last passed a check longer ago than the number of days chosen in Settings, names them, and
offers to check them all in one go. Looking for due recordings only reads each recording's
small history file, never the master, and is skipped while a recording is running.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from ..archive import reminder

log = logging.getLogger("capture.archive")

FIRST_LOOK_MILLISECONDS = 4_000
LOOK_AGAIN_MILLISECONDS = 6 * 60 * 60 * 1000  # for a window that stays open for days
NAMES_SHOWN = 3


def age(days: int) -> str:
    if days >= 365 * 2:
        return f"{days // 365} years"
    if days >= 60:
        return f"{days // 30} months"
    return f"{days} day{'' if days == 1 else 's'}"


def describe(due: list[reminder.Due], days: int, now: datetime | None = None) -> str:
    """One plain sentence about the recordings that are due."""
    names = ", ".join(item.path.name for item in due[:NAMES_SHOWN])
    if len(due) > NAMES_SHOWN:
        names += f" and {len(due) - NAMES_SHOWN} more"
    oldest = due[0]
    since = "was last checked" if oldest.ever_checked else "has not been checked since it was recorded,"
    if len(due) == 1:
        return f"Time to check {names} again: it {since} {age(oldest.days_ago(now))} ago."
    return (
        f"Time to check {len(due)} recordings again ({names}): none has been checked in the last "
        f"{age(days)}, the oldest not for {age(oldest.days_ago(now))}."
    )


class RecheckReminder(QWidget):
    """``library`` is the Library tab; ``days`` of 0 turns the reminder off."""

    found = Signal(int)  # how many recordings are due, after each look

    def __init__(self, library, days: int = reminder.DEFAULT_DAYS, now: Callable[[], datetime] | None = None):
        super().__init__()
        self.library = library
        self.days = days
        self.now = now or (lambda: datetime.now(UTC))
        self.due: list[reminder.Due] = []
        self._dismissed: set[Path] = set()
        self.text = QLabel()
        self.text.setWordWrap(True)
        self.text.setTextFormat(Qt.TextFormat.PlainText)
        self.text.setAccessibleName("Re-check reminder")
        self.check = QPushButton("Check them now")
        self.check.setToolTip("Re-read these recordings against their checksums. Nothing is changed.")
        self.check.clicked.connect(self.check_now)
        self.later = QPushButton("Not now")
        self.later.setToolTip("Hide this reminder until Capture is next started")
        self.later.clicked.connect(self.dismiss)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.text, 1)
        row.addWidget(self.check)
        row.addWidget(self.later)
        self.setVisible(False)
        self.timer = QTimer(self, interval=LOOK_AGAIN_MILLISECONDS)
        self.timer.timeout.connect(self.look)
        self.timer.start()
        QTimer.singleShot(FIRST_LOOK_MILLISECONDS, self.look)
        library.archive.completed.connect(lambda: self.look(announce=False))

    def set_days(self, days: int) -> None:
        if days != self.days:
            self.days = days
            self._dismissed.clear()
            self.look()

    def look(self, announce: bool = True) -> list[reminder.Due]:
        """Find the recordings that are due and show or hide the row."""
        if self.library.record.busy():
            return self.due  # recording has priority; the next look catches up
        index = getattr(self.library, "index", None)
        folders = [Path(record.path) for record in index.records()] if index is not None else []
        try:
            self.due = reminder.due_sessions(folders, self.days, self.now())
        except Exception:  # a reminder must never get in the way of the Library
            log.exception("Looking for recordings due a re-check failed")
            self.due = []
        shown = [item for item in self.due if item.path not in self._dismissed]
        self.setVisible(bool(shown))
        if shown:
            self.text.setText(describe(shown, self.days, self.now()))
            self.check.setText("Check it now" if len(shown) == 1 else "Check them now")
        if announce:
            self.found.emit(len(shown))
        return self.due

    def check_now(self) -> None:
        folders = [item.path for item in self.due if item.path not in self._dismissed]
        if self.library.archive.start_check_many(folders):
            self.setVisible(False)  # the result appears in the row below; completed looks again

    def dismiss(self) -> None:
        self._dismissed.update(item.path for item in self.due)
        self.setVisible(False)
