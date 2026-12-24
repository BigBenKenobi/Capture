"""Only one Capture window at a time.

Two windows would share the same job files: the second would take the first's background
check for a leftover of a crash and stop it, and would delete the unfinished file of a
conversion the first is still writing. The first window therefore holds a lock in the
state folder; a second start asks the first to come to the front and then leaves.
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path

from PySide6.QtCore import QLockFile
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from ..diagnostics import logs as diagnostics_logs

log = logging.getLogger("capture.ui.single_instance")
ALREADY_OPEN = (
    "Capture is already open.\n\nUse the window that is already open. "
    "Two windows cannot share the same recordings and conversions safely."
)


class SingleInstance:
    """Hold the lock for this process, or report that another Capture holds it."""

    def __init__(self, folder=None):
        self.folder = Path(folder) if folder else diagnostics_logs.diagnostics_dir()
        self.lock = None
        self.server = None
        self.name = f"capture-window-{os.getuid()}-" + hashlib.sha256(str(self.folder).encode()).hexdigest()[:12]

    def acquire(self):
        """True when this is the only Capture. A lock left by a crashed Capture is taken over."""
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            log.warning("Cannot create %s for the window lock: %s", self.folder, error)
            return True  # Never refuse to open over a lock that cannot be made.
        lock = QLockFile(str(self.folder / "window.lock"))
        lock.setStaleLockTime(0)  # Only a lock whose process is gone is stale, however old it is.
        if not lock.tryLock(0):
            if lock.error() is not QLockFile.LockError.LockFailedError:
                log.warning("The window lock could not be made (%s); opening anyway", lock.error())
                return True
            return False
        self.lock = lock
        return True

    def listen(self, bring_forward):
        """Call ``bring_forward()`` whenever another start of Capture asks for this window."""
        QLocalServer.removeServer(self.name)  # A crashed Capture can leave its socket behind.
        self.server = QLocalServer()
        self.server.newConnection.connect(lambda: (self.server.nextPendingConnection().close(), bring_forward()))
        if not self.server.listen(self.name):
            log.warning("Other starts of Capture cannot bring this window forward: %s", self.server.errorString())

    def ask_first_window(self):
        """Ask the Capture that holds the lock to show itself. True when it answered."""
        socket = QLocalSocket()
        socket.connectToServer(self.name)
        answered = socket.waitForConnected(1000)
        socket.close()
        return answered

    def release(self):
        if self.server is not None:
            self.server.close()
            self.server = None
        if self.lock is not None:
            self.lock.unlock()
            self.lock = None
