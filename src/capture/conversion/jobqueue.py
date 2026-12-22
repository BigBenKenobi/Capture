"""The persistent conversion queue.

The queue is a small JSON file that is rewritten atomically after every
change, so pending conversions survive closing or crashing the application.
A job that was running when the application stopped is found on the next
start, its half-written temporary file is removed, and the job is restarted
from the beginning (an encode cannot be resumed part-way).

Nothing in the queue ever points FFmpeg at an existing file as its output:
output names are allocated so they collide with neither files on disk nor
other queued jobs.
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path

from capture.conversion.command import Chapter, JobSpec
from capture.conversion.recipe import VIDEO_ENCODERS, Recipe

KIND = "conversion-queue"
HISTORY_KIND = "conversion-history"
VERSION = 1

WAITING, RUNNING, DONE, FAILED, CANCELLED = "waiting", "running", "done", "failed", "cancelled"
STATES = (WAITING, RUNNING, DONE, FAILED, CANCELLED)
UNFINISHED = (WAITING, RUNNING)
RETRYABLE = (FAILED, CANCELLED)


class QueueError(RuntimeError):
    """A queue operation could not be carried out."""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def write_json_atomic(path: Path, value) -> None:
    """Write ``value`` so that ``path`` is always either the old or the new content."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    try:
        directory = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(directory)
    except OSError:
        pass
    finally:
        os.close(directory)


def set_aside(path: Path) -> Path:
    """Move a damaged file out of the way without deleting it."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = path.with_name(f"{path.stem}.damaged-{stamp}{path.suffix}")
    number = 2
    while target.exists():
        target = path.with_name(f"{path.stem}.damaged-{stamp}-{number}{path.suffix}")
        number += 1
    os.replace(path, target)
    return target


def partial_path(output: Path) -> Path:
    """Where a job writes until its output has been validated."""
    output = Path(output)
    return output.with_name(f"{output.stem}.partial{output.suffix}")


def safe_stem(name: str, fallback: str = "export") -> str:
    stem = re.sub(r"[^\w\- ().]+", "", name).strip(" .")
    return stem[:120] or fallback


def allocate_output(folder: Path, name: str, container: str, reserved=()) -> Path:
    """A path in ``folder`` that no file and no queued job is using."""
    folder = Path(folder)
    extension = "." + container
    stem = safe_stem(name)
    taken = {Path(path) for path in reserved}
    number = 1
    while True:
        candidate = folder / (f"{stem}{extension}" if number == 1 else f"{stem} ({number}){extension}")
        if candidate not in taken and not candidate.exists() and not partial_path(candidate).exists():
            return candidate
        number += 1


@dataclass
class Job:
    id: str
    name: str
    source: str
    output: str
    recipe: dict
    start: float | None = None
    end: float | None = None
    chapters: list = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    state: str = WAITING
    error: str = ""
    notes: list = field(default_factory=list)
    progress: float = 0.0
    speed: float = 0.0
    duration: float = 0.0
    output_bytes: int = 0
    estimated_bytes: int = 0
    attempts: int = 0
    interruptions: int = 0
    added_at: str = ""
    started_at: str = ""
    finished_at: str = ""
    validation: dict | None = None

    def spec(self) -> JobSpec:
        return JobSpec(
            Path(self.source),
            Path(self.output),
            Recipe.from_dict(self.recipe),
            self.start,
            self.end,
            tuple(Chapter(float(time), str(title)) for time, title in self.chapters),
            dict(self.metadata),
        )

    def section_seconds(self) -> float:
        if self.end is not None:
            return max(0.0, self.end - (self.start or 0.0))
        return max(0.0, self.duration - (self.start or 0.0))

    def remaining_seconds(self) -> float | None:
        """Estimated processing time left for this job, when a speed is known."""
        if self.speed <= 0:
            return None
        return self.section_seconds() * (1 - self.progress) / self.speed

    @classmethod
    def from_dict(cls, data: dict) -> Job:
        known = {item.name for item in fields(cls)}
        job = cls(**{key: value for key, value in data.items() if key in known})
        for name in ("id", "source", "output"):
            if not isinstance(getattr(job, name), str) or not getattr(job, name):
                raise ValueError(f"job without a usable {name}")
        if not isinstance(job.recipe, dict) or job.state not in STATES:
            raise ValueError("job with unusable settings")
        return job


def estimate_bytes(recipe: Recipe, seconds: float, source_bytes: int = 0, source_seconds: float = 0.0) -> int:
    """A rough size for an output before it is made (refined from real progress while it runs)."""
    share = seconds / source_seconds if source_seconds > 0 else 1.0
    if recipe.video.codec == "copy":
        return int(source_bytes * share)
    frames = 2 if recipe.deinterlace.active and recipe.deinterlace.rate == "double" else 1
    if recipe.video.codec == "ffv1":
        if source_bytes:
            deeper = 1.3 if "10" in recipe.video.pix_fmt else 1.0
            return int(source_bytes * share * (1.6 if frames == 2 else 1.0) * deeper)
        return int(seconds * 9_000_000 * frames)
    encoder = VIDEO_ENCODERS[recipe.video.codec]
    efficiency = {"h264": 1.0, "hevc": 0.6, "av1": 0.5}[encoder["result"]]
    reference = {"h264": 18, "hevc": 20, "av1": 28}[encoder["result"]]
    megabits = 5.0 * efficiency * 2 ** ((reference - recipe.video.quality) / 6) * (1.4 if frames == 2 else 1.0)
    audio = recipe.audio.bitrate_kbps / 1000 if recipe.audio.codec in ("aac", "libopus") else 1.0
    return int(seconds * (megabits + audio) * 1_000_000 / 8)


class ConversionQueue:
    """The ordered list of conversion jobs, saved to ``path`` after every change."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.jobs: list[Job] = []
        self.paused = False
        self.warnings: list[str] = []
        self._lock = threading.RLock()
        self._load()

    # ------------------------------------------------------------ storage
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("kind") != KIND or not isinstance(data.get("jobs"), list):
                raise ValueError("not a conversion queue")
            version = data.get("schema_version")
            if not isinstance(version, int) or version > VERSION:
                raise ValueError(f"queue version {version!r} is newer than this application")
        except (OSError, ValueError) as error:
            aside = set_aside(self.path)
            self.warnings.append(
                f"The saved conversion queue could not be read ({error}). It was kept as "
                f"{aside.name} and a new, empty queue was started."
            )
            return
        self.paused = bool(data.get("paused", False))
        dropped = 0
        for entry in data["jobs"]:
            try:
                self.jobs.append(Job.from_dict(entry))
            except (TypeError, ValueError):
                dropped += 1
        if dropped:
            self.warnings.append(
                f"{dropped} damaged entr{'y was' if dropped == 1 else 'ies were'} left out of the queue."
            )
        interrupted = [job for job in self.jobs if job.state == RUNNING]
        for job in interrupted:
            # The application stopped while this was converting.  Only the
            # job's own temporary file is removed; then it starts again.
            partial_path(Path(job.output)).unlink(missing_ok=True)
            job.state, job.progress, job.speed, job.output_bytes = WAITING, 0.0, 0.0, 0
            job.interruptions += 1
            job.notes.append(f"{now()}: interrupted when the application closed; restarted from the beginning.")
        if interrupted or dropped:
            self.save()

    def save(self) -> None:
        with self._lock:
            write_json_atomic(
                self.path,
                {
                    "kind": KIND,
                    "schema_version": VERSION,
                    "paused": self.paused,
                    "jobs": [asdict(job) for job in self.jobs],
                },
            )

    # ------------------------------------------------------------ lookups
    def get(self, job_id: str) -> Job:
        with self._lock:
            for job in self.jobs:
                if job.id == job_id:
                    return job
        raise QueueError("That conversion is no longer in the queue.")

    def reserved_outputs(self) -> set[Path]:
        with self._lock:
            return {Path(job.output) for job in self.jobs if job.state in UNFINISHED}

    def next_waiting(self) -> Job | None:
        with self._lock:
            return next((job for job in self.jobs if job.state == WAITING), None)

    def counts(self) -> dict:
        with self._lock:
            return {state: sum(job.state == state for job in self.jobs) for state in STATES}

    def remaining_seconds(self) -> float | None:
        """Estimated time to finish everything unfinished, or None when no speed is known yet."""
        with self._lock:
            speeds = [job.speed for job in self.jobs if job.speed > 0 and job.state in (RUNNING, DONE)]
            if not speeds:
                return None
            typical = speeds[-1]
            total = 0.0
            for job in self.jobs:
                if job.state == RUNNING:
                    total += job.remaining_seconds() or job.section_seconds() * (1 - job.progress) / typical
                elif job.state == WAITING:
                    total += job.section_seconds() / typical
            return total

    # ------------------------------------------------------------ changes
    def add(
        self,
        source: Path | str,
        recipe: Recipe,
        *,
        name: str,
        folder: Path | str | None = None,
        start: float | None = None,
        end: float | None = None,
        chapters=(),
        metadata: dict | None = None,
        duration: float = 0.0,
        source_bytes: int = 0,
    ) -> Job:
        """Queue a conversion.  The output name is allocated here and never reused."""
        issues = recipe.problems()
        if issues:
            raise QueueError(" ".join(issues))
        source = Path(source)
        folder = Path(folder) if folder else default_output_folder(source)
        with self._lock:
            output = allocate_output(folder, name, recipe.container, self.reserved_outputs())
            if output.resolve() == source.resolve():
                raise QueueError("The output would replace the master.")
            section = (end if end is not None else duration) - (start or 0.0)
            job = Job(
                id=uuid.uuid4().hex,
                name=name,
                source=str(source),
                output=str(output),
                recipe=recipe.to_dict(),
                start=start,
                end=end,
                chapters=[[chapter.time, chapter.title] for chapter in chapters],
                metadata=dict(metadata or {}),
                duration=duration,
                added_at=now(),
                estimated_bytes=estimate_bytes(recipe, max(section, 0.0), source_bytes, duration),
            )
            self.jobs.append(job)
            self.save()
            return job

    def update(self, job_id: str, *, save: bool = True, **changes) -> Job:
        with self._lock:
            job = self.get(job_id)
            for key, value in changes.items():
                setattr(job, key, value)
            if save:
                self.save()
            return job

    def remove(self, job_id: str) -> None:
        with self._lock:
            job = self.get(job_id)
            if job.state == RUNNING:
                raise QueueError("Cancel the conversion before removing it.")
            self.jobs.remove(job)
            self.save()

    def clear_finished(self) -> int:
        with self._lock:
            before = len(self.jobs)
            self.jobs = [job for job in self.jobs if job.state in UNFINISHED]
            self.save()
            return before - len(self.jobs)

    def cancel(self, job_id: str) -> Job:
        """Cancel a waiting job.  A running job is cancelled through its runner."""
        with self._lock:
            job = self.get(job_id)
            if job.state == RUNNING:
                raise QueueError("This conversion is running; cancel it through the runner.")
            if job.state == WAITING:
                job.state, job.finished_at = CANCELLED, now()
                self.save()
            return job

    def retry(self, job_id: str) -> Job:
        """Put a failed or cancelled job back in line, under a free output name."""
        with self._lock:
            job = self.get(job_id)
            if job.state not in RETRYABLE:
                raise QueueError("Only failed or cancelled conversions can be retried.")
            output = Path(job.output)
            if output.exists() or output in self.reserved_outputs():
                recipe = Recipe.from_dict(job.recipe)
                job.output = str(allocate_output(output.parent, job.name, recipe.container, self.reserved_outputs()))
            job.state, job.error, job.progress, job.speed, job.output_bytes = WAITING, "", 0.0, 0.0, 0
            job.validation, job.started_at, job.finished_at = None, "", ""
            self.save()
            return job

    def move(self, job_id: str, position: int) -> None:
        """Reorder: place the job at ``position`` (0 is the front of the queue)."""
        with self._lock:
            job = self.get(job_id)
            self.jobs.remove(job)
            self.jobs.insert(max(0, min(position, len(self.jobs))), job)
            self.save()

    def move_by(self, job_id: str, offset: int) -> None:
        with self._lock:
            self.move(job_id, self.jobs.index(self.get(job_id)) + offset)

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self.paused = bool(paused)
            self.save()


def default_output_folder(source: Path) -> Path:
    """Derived files go in the recording's ``derivatives`` folder, never beside the master's name."""
    return Path(source).parent / "derivatives"


# ---------------------------------------------------------------- history


def append_history(path: Path | str, record: dict) -> None:
    """Add one conversion record to a history file, keeping a damaged file aside."""
    path = Path(path)
    conversions: list = []
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("conversions"), list):
                raise ValueError("not a conversion history")
            conversions = data["conversions"]
        except (OSError, ValueError):
            set_aside(path)
    conversions.append(record)
    write_json_atomic(path, {"kind": HISTORY_KIND, "schema_version": VERSION, "conversions": conversions})


def read_history(path: Path | str) -> list:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return list(data["conversions"])
    except (OSError, ValueError, KeyError, TypeError):
        return []
