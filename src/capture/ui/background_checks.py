"""Post-capture checks as background jobs, so the next tape can start straight away.

Each finished recording gets one "verification" job in a queue that is saved on disk. The
job is a separate low-priority process (``python -m capture.verification <session>``). A
timer asks the workload governor what is safe: while a recording is running at most one
check runs, and it is paused as soon as the recording shows any strain. A check that was
cut off (app closed, crash, power loss) starts again from the beginning the next time the
app runs. Until a check has reached a verdict the session stays "not yet verified".
"""

from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

from ..diagnostics import logs as diagnostics_logs
from ..reliability import jobs as job_states
from ..reliability.jobs import BackgroundRunner, JobQueue, integrity_state
from ..reliability.workload import WorkloadGovernor

log = logging.getLogger("capture.verification")

KIND = "verification"
POLL_MILLISECONDS = 500


def verification_command(folder):
    """The command that checks one session. Tests replace this to simulate failures."""
    return [sys.executable, "-m", "capture.verification", str(folder)]


def child_environment():
    """The app's environment with the ``capture`` package importable by the child process."""
    package_parent = str(Path(__file__).resolve().parents[2])
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [package_parent, env.get("PYTHONPATH")]))
    return env


class BackgroundChecks(QObject):
    """Owns the verification queue. ``finished`` carries the session folder and, when the
    check could not run to a verdict, a plain-language problem (otherwise an empty string)."""

    finished = Signal(str, str)
    changed = Signal()

    def __init__(self, recording=lambda: False, health=lambda: None, state_folder=None, parent=None):
        super().__init__(parent)
        folder = Path(state_folder) if state_folder else diagnostics_logs.diagnostics_dir()
        self._recording, self._health = recording, health
        self.queue = JobQueue(folder / "background-checks.json")
        self.runner = BackgroundRunner(self.queue, folder / "logs" / "checks", env=child_environment())
        self.governor = WorkloadGovernor()
        self._watched = {job.id for job in self.queue.jobs if job.state in job_states.UNFINISHED}
        self._summary = None
        self.timer = QTimer(self, interval=POLL_MILLISECONDS)
        self.timer.timeout.connect(self.poll)
        self.timer.start()

    # -- queue
    def add(self, folder):
        """Queue the check for a session unless one is already waiting or running."""
        folder = str(folder)
        for job in self.queue.for_session(folder, KIND):
            if job.state in job_states.UNFINISHED:
                return job
        # No outputs are listed on purpose: the check cleans up after an interrupted run itself,
        # and a finished check's files are evidence that a restart must not remove.
        job = self.queue.add(KIND, folder, verification_command(folder))
        self._watched.add(job.id)
        log.info("Check queued for %s", folder)
        self.changed.emit()
        return job

    def unfinished(self):
        """Session folders whose check has not reached an end yet, oldest first."""
        return [job.session for job in self.queue.jobs if job.kind == KIND and job.state in job_states.UNFINISHED]

    def status(self, folder):
        return integrity_state(self.queue, str(folder))

    def describe(self):
        """One line for the window, or an empty string when nothing is queued."""
        jobs = [job for job in self.queue.jobs if job.kind == KIND and job.state in job_states.UNFINISHED]
        if not jobs:
            return ""
        current = next((job for job in jobs if job.state in (job_states.RUNNING, job_states.PAUSED)), jobs[0])
        name = Path(current.session).name
        if current.state == job_states.PAUSED:
            text = f"Check of {name} is paused to protect the recording"
        elif current.state == job_states.RUNNING:
            text = f"Checking {name} in the background"
        elif current.state == job_states.POSTPONED:
            text = f"Check of {name} is postponed"
        else:
            text = f"Check of {name} is waiting"
        if len(jobs) > 1:
            text += f" (+{len(jobs) - 1} more)"
        return text

    def postpone(self, folder):
        for job in self.queue.for_session(str(folder), KIND):
            if job.state == job_states.PENDING:
                self.queue.postpone(job.id)
        self.changed.emit()

    def resume(self, folder):
        for job in self.queue.for_session(str(folder), KIND):
            if job.state == job_states.POSTPONED:
                self.queue.resume(job.id)
        self.changed.emit()

    # -- timer
    def poll(self):
        try:
            load = os.getloadavg()[0]
        except OSError:
            load = None
        recording = bool(self._recording())
        decision = self.governor.decide(
            time.monotonic(), recording, self._health() if recording else None, load, os.cpu_count()
        )
        self.runner.poll(decision.max_running, decision.pause, decision.reasons)
        for job_id in sorted(self._watched):
            job = self.queue.get(job_id)
            if job is None or job.state not in job_states.UNFINISHED:
                self._watched.discard(job_id)
                if job is not None:
                    problem = "" if job.state == job_states.DONE else (job.message or "The check did not finish.")
                    log.log(
                        logging.WARNING if problem else logging.INFO,
                        "Check ended for %s: %s",
                        job.session,
                        problem or "ran to the end",
                    )
                    if not problem:  # The verdict lives in the session; a finished entry is only clutter.
                        self.queue.jobs.remove(job)
                        self.queue.save()
                    self.finished.emit(job.session, problem)
        summary = self.describe()
        if summary != self._summary:
            self._summary = summary
            self.changed.emit()

    def shutdown(self):
        """Stop running checks when the app closes. They are queued again for the next start."""
        self.timer.stop()
        self.runner.shutdown()
