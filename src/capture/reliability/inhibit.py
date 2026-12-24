"""Keep the computer awake while a tape is recording.

The lock is taken through ``systemd-inhibit`` (logind), which Fedora provides.
It blocks suspend, including automatic suspend after idle time, and leaves
screen locking and screen blanking alone unless ``display_awake`` is requested.

Closing a laptop lid is a separate matter: by default logind ignores an application's
"sleep" lock when the lid closes (``LidSwitchIgnoreInhibited=yes``), so the lock also asks
for ``handle-lid-switch``, which stops logind acting on the lid at all while a tape is
recording. Where the system refuses that lock, the plain sleep lock is taken instead and
``problem`` says that closing the lid may still suspend the computer.

Crash safety: the lock belongs to a small helper process whose only job is to
read from a pipe held by the application. When the application ends for any
reason, including a crash or a kill, the pipe closes, the helper exits and
logind releases the lock. Nothing can stay inhibited after Capture is gone.
"""

import shutil
import subprocess

WHY = "Recording a tape"


class SuspendInhibitor:
    """Use as a context manager around a recording, or call ``acquire``/``release``.

    ``active`` is False when the system has no ``systemd-inhibit``; recording
    still proceeds and ``problem`` says why, so the app can warn the user.
    """

    def __init__(self, display_awake=False, why=WHY, tool="systemd-inhibit", lid=True):
        self.display_awake, self.why, self.tool = display_awake, why, tool
        self.lid = lid  # also keep a closed laptop lid from suspending the computer
        self.lid_blocked = False
        self.process = None
        self.problem = None

    def command(self, lid=None):
        # "sleep" blocks suspend and hibernate. "idle" also stops the desktop treating the
        # session as idle, which keeps the display on. "handle-lid-switch" stops logind
        # suspending when the lid closes, which it otherwise does despite a sleep lock.
        what = ["sleep"]
        if self.lid if lid is None else lid:
            what.append("handle-lid-switch")
        if self.display_awake:
            what.append("idle")
        return [self.tool, f"--what={':'.join(what)}", "--who=Capture", f"--why={self.why}", "--mode=block", "cat"]

    @property
    def active(self):
        return self.process is not None and self.process.poll() is None

    def acquire(self):
        if self.active:
            return True
        self.problem = None
        self.lid_blocked = False
        if not shutil.which(self.tool):
            self.problem = "systemd-inhibit is not installed, so the computer may suspend while recording."
            return False
        if self.lid:
            if self._start(lid=True) is None:
                self.lid_blocked = True
                return True
            # The lid lock needs its own permission; without it the sleep lock is still worth having.
        detail = self._start(lid=False)
        if detail is None:
            if self.lid:
                self.problem = (
                    "The system did not allow Capture to keep the computer awake with the lid closed. "
                    "Keep the laptop lid open while recording."
                )
            return True
        self.problem = f"Could not block suspend: {detail}"
        return False

    def _start(self, lid):
        """Start the helper. Returns ``None`` when the lock is held, otherwise why it is not."""
        try:
            self.process = subprocess.Popen(
                self.command(lid),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as error:
            self.process = None
            return str(error)
        try:  # A refusal (no logind, no permission) makes the helper exit at once.
            self.process.wait(timeout=0.3)
        except subprocess.TimeoutExpired:
            return None
        detail = self.process.stderr.read().decode(errors="replace").strip()
        self._close()
        return detail or "systemd-inhibit exited"

    def _close(self):
        process, self.process = self.process, None
        if process is None:
            return
        for stream in (process.stdin, process.stderr):
            try:
                stream.close()
            except OSError:
                pass

    def release(self):
        process = self.process
        if process is None:
            return
        self._close()  # Closing the pipe ends the helper, which releases the lock.
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False
