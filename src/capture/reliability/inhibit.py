"""Keep the computer awake while a tape is recording.

The lock is taken through ``systemd-inhibit`` (logind), which Fedora provides.
It blocks suspend, including automatic suspend after idle time, and leaves
screen locking and screen blanking alone unless ``display_awake`` is requested.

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

    def __init__(self, display_awake=False, why=WHY, tool="systemd-inhibit"):
        self.display_awake, self.why, self.tool = display_awake, why, tool
        self.process = None
        self.problem = None

    def command(self):
        # "sleep" blocks suspend and hibernate. "idle" also stops the desktop treating the
        # session as idle, which keeps the display on.
        what = "sleep:idle" if self.display_awake else "sleep"
        return [self.tool, f"--what={what}", "--who=Capture", f"--why={self.why}", "--mode=block", "cat"]

    @property
    def active(self):
        return self.process is not None and self.process.poll() is None

    def acquire(self):
        if self.active:
            return True
        self.problem = None
        if not shutil.which(self.tool):
            self.problem = "systemd-inhibit is not installed, so the computer may suspend while recording."
            return False
        try:
            self.process = subprocess.Popen(
                self.command(),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as error:
            self.problem = f"Could not block suspend: {error}"
            return False
        try:  # A refusal (no logind, no permission) makes the helper exit at once.
            self.process.wait(timeout=0.3)
        except subprocess.TimeoutExpired:
            return True
        detail = self.process.stderr.read().decode(errors="replace").strip()
        self._close()
        self.problem = f"Could not block suspend: {detail or 'systemd-inhibit exited'}"
        return False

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
