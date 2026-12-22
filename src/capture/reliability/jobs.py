"""A persistent queue of background jobs (verification first, then conversion and the rest).

The queue is one JSON file, rewritten atomically on every change, so pending
work survives a restart or a crash. A job that was running when the app died is
found on the next start: any orphaned process is stopped, its partial outputs
are removed and the job is queued again from the beginning. A job's failure is
recorded on the job and never raised into the recorder.

Jobs are separate processes at idle CPU and disk priority. They can be paused
and resumed without losing work (SIGSTOP/SIGCONT), which is how the workload
governor protects a recording.

Until its verification job is ``done``, a recording is unverified:
:func:`integrity_state` returns ``pending`` or ``checking``, never a pass.
"""

import itertools
import os
import shutil
import signal
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ._io import read_json, utc_now, write_json_atomic
from .workload import priority

SCHEMA = {"schema": "capture.job-queue", "schema_version": 1}
PENDING, RUNNING, PAUSED, POSTPONED, DONE, FAILED, CANCELLED = (
    "pending",
    "running",
    "paused",
    "postponed",
    "done",
    "failed",
    "cancelled",
)
UNFINISHED = (PENDING, RUNNING, PAUSED, POSTPONED)
PROTECTED_NAMES = {"master.mkv", "source.framehash", "session.json", "report.json", "tape.json"}


@dataclass
class Job:
    id: str
    kind: str
    session: str
    argv: list
    state: str = PENDING
    outputs: list = field(default_factory=list)  # files this job creates; removed before a restart
    total_seconds: float | None = None  # media duration, to turn FFmpeg's out_time into progress
    progress: float | None = None
    attempts: int = 0
    interruptions: int = 0
    pid: int | None = None
    process_start: int | None = None
    returncode: int | None = None
    message: str = ""
    log: str | None = None
    created: str = ""
    updated: str = ""


def _process_start(pid):
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _signal_group(pid, number):
    try:
        os.killpg(pid, number)
    except (ProcessLookupError, PermissionError):
        pass


class JobQueue:
    def __init__(self, path):
        self.path = Path(path)
        self.jobs = []
        self.problem = None
        value, problem = read_json(self.path)
        if problem and problem != "missing":
            # Keep the damaged file for inspection and carry on with an empty queue.
            for number in itertools.count(1):
                aside = self.path.with_name(f"{self.path.name}.damaged-{number}")
                if not aside.exists():
                    shutil.copy2(self.path, aside)
                    break
            self.problem = f"The job list was damaged and has been set aside as {aside.name}."
        entries = value.get("jobs") if isinstance(value, dict) else None
        known = set(Job.__dataclass_fields__)
        for entry in entries if isinstance(entries, list) else []:
            try:
                self.jobs.append(Job(**{key: item for key, item in entry.items() if key in known}))
            except (TypeError, AttributeError):
                self.problem = self.problem or "Some entries in the job list were unreadable and were skipped."
        if self._requeue_interrupted() or self.problem:
            self.save()

    def _requeue_interrupted(self):
        """Jobs left running by a previous run of the app start again from the beginning."""
        changed = False
        for job in self.jobs:
            if job.state in (RUNNING, PAUSED):
                if job.pid and job.process_start is not None and _process_start(job.pid) == job.process_start:
                    _signal_group(job.pid, signal.SIGCONT)
                    _signal_group(job.pid, signal.SIGKILL)  # An orphan from the crashed app.
                remove_outputs(job)
                job.state, job.pid, job.process_start, job.progress = PENDING, None, None, None
                job.interruptions += 1
                job.message = "Interrupted when the app closed; it will start again."
                job.updated = utc_now()
                changed = True
        return changed

    def save(self):
        write_json_atomic(self.path, {**SCHEMA, "jobs": [asdict(job) for job in self.jobs]})

    def add(self, kind, session, argv, outputs=(), total_seconds=None):
        """Queue a job. Asking twice for the same unfinished work returns the existing job."""
        session = str(session)
        for job in self.jobs:
            if job.kind == kind and job.session == session and job.state in UNFINISHED and job.argv == list(argv):
                return job
        for output in outputs:
            if Path(output).name in PROTECTED_NAMES:
                raise ValueError(f"A background job may not write {Path(output).name}.")
        job = Job(
            uuid.uuid4().hex[:12],
            kind,
            session,
            [str(part) for part in argv],
            outputs=[str(output) for output in outputs],
            total_seconds=total_seconds,
            created=utc_now(),
            updated=utc_now(),
        )
        self.jobs.append(job)
        self.save()
        return job

    def get(self, job_id):
        return next((job for job in self.jobs if job.id == job_id), None)

    def set_state(self, job, state, message=None):
        job.state, job.updated = state, utc_now()
        if message is not None:
            job.message = message
        self.save()

    def postpone(self, job_id):
        job = self.get(job_id)
        if job and job.state == PENDING:
            self.set_state(job, POSTPONED, "Postponed.")
        return job

    def resume(self, job_id):
        job = self.get(job_id)
        if job and job.state in (POSTPONED, FAILED, CANCELLED):
            self.set_state(job, PENDING, "")
        return job

    def waiting(self):
        """Pending jobs, most important kind first, oldest first within a kind."""
        pending = [(priority(job.kind), index, job) for index, job in enumerate(self.jobs) if job.state == PENDING]
        return [job for _, _, job in sorted(pending, key=lambda item: item[:2])]

    def for_session(self, session, kind=None):
        return [job for job in self.jobs if job.session == str(session) and kind in (None, job.kind)]


def remove_outputs(job):
    """Delete a job's own partial outputs so it can run again. Never a master or its evidence."""
    for output in job.outputs:
        path = Path(output)
        if path.name in PROTECTED_NAMES:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def integrity_state(queue, session):
    """What the library may show for a session's verification: pending, checking, failed or done.

    ``done`` only means the check ran to the end; the pass or fail verdict is in
    the session's own report. With no job at all the answer is ``None``.
    """
    jobs = queue.for_session(session, "verification")
    if not jobs:
        return None
    states = {job.state for job in jobs}
    if states & {RUNNING, PAUSED}:
        return "checking"
    if states & {PENDING, POSTPONED}:
        return "pending"
    return "done" if jobs[-1].state == DONE else "failed"


class BackgroundRunner:
    """Run queued jobs as low-priority processes. Call :meth:`poll` from a timer.

    Nothing in here raises for a failing job, so a broken conversion or
    verification cannot disturb a recording.
    """

    def __init__(self, queue, log_folder=None, env=None):
        self.queue = queue
        self.env = dict(env) if env is not None else None  # None: the app's own environment
        self.log_folder = Path(log_folder) if log_folder else None
        self._running = {}  # job id -> (process, log handle)
        self.paused = False
        self.pause_reasons = ()

    @staticmethod
    def _low_priority(argv):
        wrapped = list(argv)
        if shutil.which("nice"):
            wrapped = ["nice", "-n", "19", *wrapped]
        if shutil.which("ionice"):
            wrapped = ["ionice", "-c", "3", *wrapped]
        return wrapped

    def _start(self, job):
        remove_outputs(job)
        job.attempts += 1
        job.progress, job.returncode = None, None
        handle = None
        try:
            if self.log_folder:
                self.log_folder.mkdir(parents=True, exist_ok=True)
                log = self.log_folder / f"{job.kind}-{job.id}-attempt{job.attempts}.log"
                handle = log.open("wb")
                job.log = str(log)
            process = subprocess.Popen(
                self._low_priority(job.argv),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=handle or subprocess.DEVNULL,
                start_new_session=True,
                env=self.env,
            )
        except OSError as error:
            if handle:
                handle.close()
            self.queue.set_state(job, FAILED, f"Could not start: {error}")
            return
        os.set_blocking(process.stdout.fileno(), False)
        job.pid, job.process_start = process.pid, _process_start(process.pid)
        self._running[job.id] = (process, handle, bytearray())
        self.queue.set_state(job, RUNNING, "")

    def _read_progress(self, job, process, buffer):
        try:
            while chunk := os.read(process.stdout.fileno(), 65536):
                buffer.extend(chunk)
        except (BlockingIOError, OSError):
            pass
        *lines, rest = bytes(buffer).split(b"\n")
        del buffer[: len(buffer) - len(rest)]
        for line in lines:
            key, _, value = line.decode(errors="replace").strip().partition("=")
            try:
                if key == "progress" and value not in ("continue", "end"):
                    job.progress = min(1.0, max(0.0, float(value)))
                elif key == "out_time_us" and job.total_seconds:
                    job.progress = min(1.0, max(0.0, int(value) / 1e6 / job.total_seconds))
            except ValueError:
                pass

    def _finish(self, job, process, handle):
        process.stdout.close()
        if handle:
            handle.close()
        job.pid, job.process_start, job.returncode = None, None, process.returncode
        if job.state == CANCELLED:
            remove_outputs(job)
            self.queue.save()
        elif process.returncode == 0:
            job.progress = 1.0
            self.queue.set_state(job, DONE, "")
        else:
            remove_outputs(job)
            self.queue.set_state(
                job,
                FAILED,
                f"Exited with status {process.returncode}." + (f" See {Path(job.log).name}." if job.log else ""),
            )

    def poll(self, max_running=1, pause=False, reasons=()):
        """Reap finished jobs, apply pause/resume and start waiting jobs up to ``max_running``."""
        for job_id, (process, handle, buffer) in list(self._running.items()):
            job = self.queue.get(job_id)
            self._read_progress(job, process, buffer)
            if process.poll() is not None:
                del self._running[job_id]
                self._finish(job, process, handle)
        if pause != self.paused or (pause and tuple(reasons) != self.pause_reasons):
            self.paused, self.pause_reasons = pause, tuple(reasons)
            for job_id, (process, _, _) in self._running.items():
                job = self.queue.get(job_id)
                if job.state not in (RUNNING, PAUSED):
                    continue
                _signal_group(process.pid, signal.SIGSTOP if pause else signal.SIGCONT)
                self.queue.set_state(
                    job,
                    PAUSED if pause else RUNNING,
                    ("Paused to protect the recording: " + "; ".join(reasons)) if pause else "",
                )
        if not pause:
            for job in self.queue.waiting():
                if len(self._running) >= max_running:
                    break
                self._start(job)
        return len(self._running)

    def cancel(self, job_id):
        job = self.queue.get(job_id)
        if job is None or job.state in (DONE, CANCELLED):
            return job
        self.queue.set_state(job, CANCELLED, "Cancelled.")
        entry = self._running.get(job_id)
        if entry:
            _signal_group(entry[0].pid, signal.SIGCONT)
            _signal_group(entry[0].pid, signal.SIGTERM)
        return job

    def shutdown(self, timeout=5.0):
        """Stop every running job when the app closes; they are queued again for next time."""
        for process, _, _ in self._running.values():
            _signal_group(process.pid, signal.SIGCONT)
            _signal_group(process.pid, signal.SIGTERM)
        deadline = time.monotonic() + timeout
        for job_id, (process, handle, _) in list(self._running.items()):
            try:
                process.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                _signal_group(process.pid, signal.SIGKILL)
                process.wait()
            process.stdout.close()
            if handle:
                handle.close()
            job = self.queue.get(job_id)
            if job.state in (RUNNING, PAUSED):
                remove_outputs(job)
                job.pid = job.process_start = job.progress = None
                job.interruptions += 1
                self.queue.set_state(job, PENDING, "Stopped when the app closed; it will start again.")
            else:
                job.pid = job.process_start = None
                remove_outputs(job)
                self.queue.save()
        self._running.clear()
