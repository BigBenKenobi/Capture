"""Run conversion jobs: one job at a time, safely, with progress and a full record.

What happens to one job:

1. The master is checked (it must exist and differ from the output) and its
   size and modification time are noted.
2. FFmpeg's abilities and the recipe are checked; optional QTGMC falls back to
   a built-in deinterlacer when VapourSynth is missing.
3. When loudness normalisation is on, the programme is measured first so the
   gain is applied linearly and reproducibly.
4. FFmpeg writes to a temporary ``.partial`` file at low priority.
5. The finished file is validated (see :mod:`capture.conversion.validate`).
6. Only then is it given its final name, without ever replacing a file.
7. A conversion record (recipe, exact commands, versions, validation) is
   written beside the output and added to the recording's history.
8. The master is checked again to prove it was not modified.

On failure or cancellation the temporary file is removed and the log is kept.
Background work never outranks recording: jobs run niced, can be paused at
any moment (the FFmpeg process is frozen, not killed) and can be limited to a
number of threads.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from capture import __version__
from capture.conversion import jobqueue
from capture.conversion.capabilities import Capabilities, Tools, detect
from capture.conversion.command import ConversionError, JobSpec, Plan, build_plan, probe_source
from capture.conversion.jobqueue import CANCELLED, DONE, FAILED, RUNNING, ConversionQueue, Job
from capture.conversion.recipe import Recipe
from capture.conversion.validate import validate_output
from capture.metadata import schema
from capture.restoration.audio import parse_loudness
from capture.restoration.deinterlace import qtgmc_status

RECORD_KIND = "conversion-record"
MINIMUM_FREE_BYTES = 200 * 1024 * 1024


class Cancelled(Exception):
    """The person cancelled the job."""


@dataclass(frozen=True)
class Progress:
    fraction: float = 0.0
    speed: float = 0.0
    frames_per_second: float = 0.0
    output_bytes: int = 0
    estimated_bytes: int = 0
    remaining_seconds: float | None = None
    stage: str = "converting"


class Control:
    """Cancel and pause switches shared between the interface and a running job."""

    def __init__(self) -> None:
        self.cancel = threading.Event()
        self.pause = threading.Event()


@dataclass
class RunnerSettings:
    tools: Tools
    capabilities: Capabilities
    qtgmc_available: bool = False
    qtgmc_detail: str = ""
    threads: int | None = None
    niceness: int = 10
    decode_check: bool = True
    qtgmc_checked: bool = False

    @classmethod
    def detect(cls, tools: Tools | None = None, *, check_qtgmc: bool = True, **options) -> RunnerSettings:
        tools = tools or Tools.from_environment()
        settings = cls(tools, detect(tools), **options)
        if check_qtgmc:
            settings.check_qtgmc()
        return settings

    def check_qtgmc(self) -> None:
        """Look for VapourSynth and QTGMC (can take a second or two when VapourSynth is installed)."""
        status = qtgmc_status(self.tools.vspipe)
        self.qtgmc_available, self.qtgmc_detail, self.qtgmc_checked = status.available, status.detail, True


def parse_progress(block: dict, duration: float, estimated_bytes: int = 0) -> Progress:
    """Turn one ``-progress`` report from FFmpeg into a :class:`Progress`."""

    def number(key: str) -> float:
        try:
            return float(str(block.get(key, "")).rstrip("x"))
        except ValueError:
            return 0.0

    done = number("out_time_us") / 1e6 or number("out_time_ms") / 1e6
    fraction = min(1.0, max(0.0, done / duration)) if duration > 0 else 0.0
    speed = number("speed")
    size = int(number("total_size"))
    estimate = int(size / fraction) if fraction >= 0.02 and size else estimated_bytes
    remaining = (duration - done) / speed if speed > 0 and duration > 0 else None
    return Progress(fraction, speed, number("fps"), size, estimate, remaining)


def source_identity(path: Path) -> dict:
    """Cheap facts that prove whether a master changed: size, modification time, recorded checksum."""
    status = path.stat()
    identity: dict = {"path": str(path), "bytes": status.st_size, "modified_ns": status.st_mtime_ns}
    manifest = path.parent / "manifest.sha256"
    try:
        for line in manifest.read_text(encoding="utf-8").splitlines():
            digest, _, name = line.strip().partition(" ")
            if name.strip().lstrip("*") == path.name and len(digest) == 64:
                identity["sha256_from_manifest"] = digest
    except OSError:
        pass
    return identity


def publish(partial: Path, final: Path) -> None:
    """Give a validated file its final name.  Never replaces an existing file."""
    try:
        os.link(partial, final)  # Atomic, and fails if the name is taken.
    except FileExistsError:
        raise ConversionError(f"{final.name} already exists; the new file was not allowed to replace it.") from None
    except OSError:
        # Filesystems without hard links (exFAT, some network shares).
        if final.exists():
            raise ConversionError(f"{final.name} already exists; the new file was not allowed to replace it.") from None
        os.rename(partial, final)
        return
    partial.unlink()


class _Processes:
    """The FFmpeg process (and the QTGMC producer in front of it) for one job."""

    def __init__(self, plan: Plan, log, niceness: int):
        self.members: list[subprocess.Popen] = []
        previous = None
        try:
            for index, command in enumerate(plan.commands):
                last = index == len(plan.commands) - 1
                process = subprocess.Popen(
                    list(command),
                    stdin=previous.stdout if previous else subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=log,
                    text=last,
                    # One process group for the whole job, so it can be frozen or stopped together.
                    process_group=self.members[0].pid if previous else 0,
                )
                if previous is not None and previous.stdout is not None:
                    previous.stdout.close()
                self.members.append(process)
                previous = process
        except OSError as error:
            self.stop()
            raise ConversionError(f"Could not start {plan.commands[len(self.members)][0]}: {error}") from error
        for process in self.members:
            try:
                os.setpriority(os.PRIO_PROCESS, process.pid, niceness)
            except OSError:
                pass
        self.main = self.members[-1]
        self.frozen = False

    def _signal(self, number: int) -> None:
        try:
            os.killpg(self.members[0].pid, number)
        except (OSError, IndexError):
            pass

    def freeze(self, frozen: bool) -> None:
        if frozen != self.frozen:
            self._signal(signal.SIGSTOP if frozen else signal.SIGCONT)
            self.frozen = frozen

    def stop(self) -> None:
        if not self.members:
            return
        self._signal(signal.SIGCONT)
        self._signal(signal.SIGTERM)
        deadline = time.monotonic() + 5
        for process in self.members:
            try:
                process.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                self._signal(signal.SIGKILL)
                process.wait()

    def wait(self) -> list[int]:
        return [process.wait() for process in self.members]


def _append(path: Path, text: str) -> None:
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)
    except OSError:
        pass


def _tail(path: Path, lines: int = 6) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
    except OSError:
        return ""
    useful = [line for line in text if line.strip() and not line.startswith("#")]
    return " / ".join(useful[-lines:])


def _measure_loudness(plan: Plan, recipe: Recipe, log, control: Control) -> Recipe:
    """Run the measuring pass and return the recipe with the measurement stored in it."""
    process = subprocess.Popen(
        list(plan.loudness_command or ()), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    output: list[bytes] = []
    reader = threading.Thread(target=lambda: output.append(process.stderr.read()), daemon=True)  # type: ignore[union-attr]
    reader.start()
    while process.poll() is None:
        if control.cancel.is_set():
            process.kill()
            process.wait()
            raise Cancelled()
        time.sleep(0.1)
    reader.join()
    text = b"".join(output).decode(errors="replace")
    log.write("# loudness measurement\n" + text + "\n")
    log.flush()
    if process.returncode != 0:
        raise ConversionError("The loudness of the audio could not be measured.")
    try:
        measured = parse_loudness(text)
    except ValueError as error:
        raise ConversionError(str(error)) from error
    loudness = replace(recipe.audio_restoration.loudness, measured=measured)
    return replace(recipe, audio_restoration=replace(recipe.audio_restoration, loudness=loudness))


def record_path(output: Path) -> Path:
    """The conversion record beside an output: ``<name>.convert.json``."""
    return output.with_name(output.stem + ".convert.json")


def log_path(output: Path) -> Path:
    return output.with_name(output.stem + ".convert.log")


@schema.migration(schema.RECIPE, 1)
def _record_from_version_1(document: dict) -> dict:
    """Version 1 records (the first Convert tab) held one command and its settings.

    Nothing is dropped: the old keys stay, and the command is also presented where
    version 2 keeps commands.  The old settings are not a recipe and are not converted.
    """
    document.setdefault("kind", RECORD_KIND)
    command = document.get("command")
    if isinstance(command, list):
        document.setdefault("plan", {"commands": [command], "video_filters": [], "audio_filters": [], "notes": []})
    source = document.get("source")
    if isinstance(source, str):
        document["source"] = {"path": source}
    return document


def run_spec(
    spec: JobSpec,
    settings: RunnerSettings,
    *,
    control: Control | None = None,
    on_progress: Callable[[Progress], None] | None = None,
    history: Path | None = None,
    estimated_bytes: int = 0,
) -> dict:
    """Convert one job from start to finish and return its conversion record.

    Raises :class:`ConversionError` (with a plain explanation) on failure and
    :class:`Cancelled` if cancelled.  The master is never opened for writing.
    """
    control = control or Control()
    notify = on_progress or (lambda progress: None)
    source, final = Path(spec.source), Path(spec.output)
    partial = jobqueue.partial_path(final)
    log_file = log_path(final)
    started = jobqueue.now()
    clock = time.monotonic()

    if not source.is_file():
        raise ConversionError(f"The master {source.name} cannot be found. Is its drive connected?")
    if final.resolve() == source.resolve() or partial.resolve() == source.resolve():
        raise ConversionError("The output would replace the master.")
    if final.exists():
        raise ConversionError(f"{final.name} already exists; it will not be replaced.")
    before = source_identity(source)
    missing = settings.capabilities.missing(spec.recipe, settings.qtgmc_available)
    if missing:
        raise ConversionError(" ".join(missing))
    try:
        final.parent.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(final.parent).free
    except OSError as error:
        raise ConversionError(f"The output folder cannot be used: {error}") from error
    needed = max(MINIMUM_FREE_BYTES, estimated_bytes if spec.recipe.video.codec in ("ffv1", "copy") else 0)
    if free < needed:
        raise ConversionError(
            f"Not enough free space in {final.parent}: {free / 1e9:.1f} GB free, about {needed / 1e9:.1f} GB needed."
        )

    probe = probe_source(source, settings.tools)
    recipe = spec.recipe
    support_files: list[Path] = []
    try:
        with open(log_file, "w", encoding="utf-8") as log:
            partial.unlink(missing_ok=True)  # Only ever this job's own leftover.

            def plan_for(current: Recipe) -> Plan:
                return build_plan(
                    replace(spec, recipe=current),
                    probe,
                    tools=settings.tools,
                    qtgmc_available=settings.qtgmc_available,
                    output=partial,
                    threads=settings.threads,
                )

            plan = plan_for(recipe)
            if plan.loudness_command:
                notify(Progress(stage="measuring loudness", estimated_bytes=estimated_bytes))
                recipe = _measure_loudness(plan, recipe, log, control)
                plan = plan_for(recipe)
            for path, text in plan.files.items():
                Path(path).write_text(text, encoding="utf-8")
                support_files.append(Path(path))
            for command in plan.commands:
                log.write("# " + " ".join(command) + "\n")
            log.flush()

            processes = _Processes(plan, log, settings.niceness)
            try:
                block: dict = {}
                assert processes.main.stdout is not None
                watcher_done = threading.Event()

                def watch() -> None:
                    while not watcher_done.wait(0.1):
                        if control.cancel.is_set():
                            processes.stop()
                            return
                        processes.freeze(control.pause.is_set())

                watcher = threading.Thread(target=watch, daemon=True)
                watcher.start()
                try:
                    for line in processes.main.stdout:
                        key, _, value = line.strip().partition("=")
                        block[key] = value
                        if key == "progress":
                            notify(parse_progress(block, plan.expected.duration, estimated_bytes))
                            block = {}
                    codes = processes.wait()
                finally:
                    watcher_done.set()
                    watcher.join()
            except BaseException:
                processes.stop()
                raise
            if control.cancel.is_set():
                raise Cancelled()
            if any(codes):
                detail = _tail(log_file)
                raise ConversionError(f"FFmpeg stopped with an error. {detail}".strip())

            notify(Progress(1.0, stage="validating", output_bytes=partial.stat().st_size))
            report = validate_output(
                partial,
                plan.expected,
                settings.tools,
                decode=settings.decode_check,
                source=source,
                source_start=float(spec.start or 0.0),
                source_duration=plan.expected.duration if (spec.start or spec.end is not None) else None,
            )
            log.write("# validation: " + report.summary() + "\n")
            if not report.passed:
                raise ConversionError(f"The finished file failed validation and was discarded. {report.summary()}")

            after = source_identity(source)
            unchanged = (before["bytes"], before["modified_ns"]) == (after["bytes"], after["modified_ns"])
            if not unchanged:
                raise ConversionError(
                    "The master changed while it was being converted. The output was discarded; "
                    "check the master's integrity."
                )
            publish(partial, final)
    except BaseException as error:
        partial.unlink(missing_ok=True)
        outcome = "cancelled" if isinstance(error, (Cancelled, KeyboardInterrupt)) else f"failed: {error}"
        _append(log_file, f"# Outcome: {outcome}\n")
        raise
    finally:
        for path in support_files:
            path.unlink(missing_ok=True)

    _append(log_file, "# Outcome: completed\n")
    report_data = report.to_dict()
    report_data["path"] = str(final)
    record = {
        "kind": RECORD_KIND,
        "application": __version__,
        "ffmpeg": settings.capabilities.version_text,
        "ffmpeg_configuration": settings.capabilities.configuration,
        "started_at": started,
        "finished_at": jobqueue.now(),
        "processing_seconds": round(time.monotonic() - clock, 3),
        "source": before,
        "master_unchanged": True,
        "section": {"start": spec.start, "end": spec.end},
        "chapters": [[chapter.time, chapter.title] for chapter in spec.chapters],
        "metadata": dict(spec.metadata),
        "output": {"path": str(final), "bytes": final.stat().st_size},
        "recipe": recipe.to_dict(),
        "recipe_fingerprint": recipe.fingerprint(),
        "plan": {
            **plan.describe(),
            "commands": [
                [str(final) if part == str(partial) else part for part in command] for command in plan.commands
            ],
        },
        "validation": report_data,
        "log": str(log_file),
    }
    record = schema.stamp(schema.RECIPE, record)
    jobqueue.write_json_atomic(record_path(final), record)
    if history is not None:
        try:
            jobqueue.append_history(history, record)
        except OSError:
            pass  # The record beside the output is the authoritative copy.
    return record


def spec_from_record(record: dict, output: Path | str) -> JobSpec:
    """Rebuild the job that produced a conversion record, to reproduce it as ``output``."""
    from capture.conversion.command import Chapter

    section = record.get("section") or {}
    return JobSpec(
        Path(record["source"]["path"]),
        Path(output),
        Recipe.from_dict(record["recipe"]),
        section.get("start"),
        section.get("end"),
        tuple(Chapter(float(time_), str(title)) for time_, title in record.get("chapters", [])),
        dict(record.get("metadata", {})),
    )


def default_history(source: Path) -> Path:
    return Path(source).parent / "reports" / "conversion-history.json"


class QueueWorker:
    """Works through a :class:`ConversionQueue` on a background thread.

    ``on_change`` is called (from the worker thread) whenever a job's state or
    progress changes, so an interface can redraw.  ``pause`` freezes the
    running FFmpeg process immediately and is what the recorder calls to keep
    recording ahead of background work; the paused state survives a restart.
    """

    SAVE_INTERVAL = 5.0

    def __init__(
        self,
        queue: ConversionQueue,
        settings: RunnerSettings,
        *,
        on_change: Callable[[Job | None], None] | None = None,
        history_for: Callable[[Path], Path | None] = default_history,
    ):
        self.queue = queue
        self.settings = settings
        self.on_change = on_change or (lambda job: None)
        self.history_for = history_for
        self.current: Job | None = None
        self.control = Control()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        if queue.paused:
            self.control.pause.set()

    # ------------------------------------------------------------ controls
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._work, name="capture-conversions", daemon=True)
        self._thread.start()

    @property
    def started(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def wake(self) -> None:
        self._wake.set()

    def pause(self) -> None:
        self.queue.set_paused(True)
        self.control.pause.set()
        self.on_change(self.current)

    def resume(self) -> None:
        self.queue.set_paused(False)
        self.control.pause.clear()
        self._wake.set()
        self.on_change(self.current)

    def cancel(self, job_id: str) -> None:
        current = self.current
        if current is not None and current.id == job_id:
            self.control.cancel.set()
        else:
            self.queue.cancel(job_id)
            self.on_change(None)

    def stop(self, timeout: float = 15.0) -> None:
        """Stop working.  A running job goes back to waiting and restarts next time."""
        self._stop.set()
        self.control.cancel.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)

    def busy(self) -> bool:
        return self.current is not None

    def wait_until_idle(self, timeout: float = 60.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.current is None and (self.queue.paused or self.queue.next_waiting() is None):
                return True
            time.sleep(0.05)
        return False

    # ------------------------------------------------------------ the loop
    def _work(self) -> None:
        while not self._stop.is_set():
            job = None if self.queue.paused else self.queue.next_waiting()
            if job is None:
                self._wake.wait(0.5)
                self._wake.clear()
                continue
            self._run(job)

    def _run(self, job: Job) -> None:
        self.control.cancel.clear()
        self.current = job
        self.queue.update(job.id, state=RUNNING, started_at=jobqueue.now(), attempts=job.attempts + 1, error="")
        self.on_change(job)
        last_save = time.monotonic()

        def progress(update: Progress) -> None:
            nonlocal last_save
            save = time.monotonic() - last_save >= self.SAVE_INTERVAL
            self.queue.update(
                job.id,
                save=save,
                progress=update.fraction,
                speed=update.speed or job.speed,
                output_bytes=update.output_bytes,
                estimated_bytes=update.estimated_bytes or job.estimated_bytes,
            )
            if save:
                last_save = time.monotonic()
            self.on_change(job)

        try:
            spec = job.spec()
            record = run_spec(
                spec,
                self.settings,
                control=self.control,
                on_progress=progress,
                history=self.history_for(spec.source),
                estimated_bytes=job.estimated_bytes,
            )
        except Cancelled:
            if self._stop.is_set():
                # Shutting down, not a decision about this job: it runs again next time.
                self.queue.update(job.id, state=jobqueue.WAITING, progress=0.0, speed=0.0, output_bytes=0)
            else:
                self.queue.update(job.id, state=CANCELLED, finished_at=jobqueue.now(), progress=0.0, speed=0.0)
        except Exception as error:  # noqa: BLE001 - every failure must land in the queue, never crash the worker
            message = str(error) if isinstance(error, (ConversionError, ValueError)) else f"Unexpected error: {error!r}"
            self.queue.update(job.id, state=FAILED, error=message, finished_at=jobqueue.now(), speed=0.0)
        else:
            self.queue.update(
                job.id,
                state=DONE,
                progress=1.0,
                finished_at=jobqueue.now(),
                output_bytes=record["output"]["bytes"],
                estimated_bytes=record["output"]["bytes"],
                recipe=record["recipe"],
                notes=[*job.notes, *record["plan"]["notes"]],
                validation=record["validation"],
            )
        finally:
            self.current = None
            self.control.cancel.clear()
            self.on_change(job)
