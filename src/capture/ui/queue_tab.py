"""The Queue tab: line up a stack of tapes and move through them with little typing.

The queue itself is ``capture.workflow.batch.BatchSession`` (saved in the
library folder, so it survives restarts).  This tab fills in the Record tab's
tape name from the queue, follows each recording as it starts and finishes,
writes the queued details into the recording's ``tape.json`` and shows the
progress of the whole session.  It never starts or stops a recording itself.

Once tapes are recorded, the whole stack can be backed up or given viewing
copies with one button each.  Both only read the masters, and both give way to
a recording: a backup stops when one starts and can be run again afterwards.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import fields
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .. import archive
from ..metadata.session import load_session
from ..metadata.states import RecordingState
from ..metadata.tape import TapeMetadata, load_tape, save_tape
from ..workflow.batch import BatchSession, TapeItem
from .archive_actions import backup_job

log = logging.getLogger("capture.workflow")

TEMPLATE = "Every tape"
TEMPLATE_FIELDS = (
    ("tape_format", "Tape format", "VHS, S-VHS, VHS-C, Video8…"),
    ("recording_mode", "Recording mode", "SP, LP or EP"),
    ("playback_deck", "Playback deck", ""),
    ("capture_device", "Capture device", ""),
    ("location", "Location", ""),
    ("tags", "Tags", "Separated by commas"),
)
STATES = {"queued": "Waiting", "recording": "Recording now", "recorded": "Recorded", "interrupted": "Interrupted"}
STEP_WORDS = {"pending": "waiting", "running": "running", "done": "done", "failed": "FAILED"}


def backup_failure(error: Exception) -> str:
    """Why one tape was not backed up, in plain words."""
    if isinstance(error, archive.SourceIntegrityError):
        return f"not backed up: {error}. The existing backup was left untouched"
    if isinstance(error, archive.InsufficientSpace):
        return f"{error}. Nothing in the backup was changed"
    if isinstance(error, archive.NoMasters):
        return "there is no master recording in the folder"
    return str(error) or type(error).__name__


def copy_state(job, jobs) -> str:
    """Where a viewing-copy job has got to: waiting, done, failed or gone (cancelled or removed)."""
    key = getattr(job, "id", None)
    current = next((other for other in jobs if (getattr(other, "id", None) == key if key else other is job)), None)
    if current is None:
        return "gone"
    state = str(current.state).lower()
    if state.startswith("done"):
        return "done"
    if state.startswith("failed"):
        return "failed"
    return "gone" if state.startswith("cancel") else "waiting"


class QueueTab(QWidget):
    """``record`` is the Record tab: ``root``, ``tape`` (the name box), ``output``, ``busy()``,
    ``recorded`` and ``bridge.phase``."""

    batch_finished = Signal(str, int, int)  # "backup" or "conversion", tapes done, tapes failed
    backup_step = Signal(str, str, str)  # queue item id, step state, detail (from the backup thread)
    backup_progress = Signal(str)
    backup_ended = Signal(str)

    def __init__(self, record):
        super().__init__()
        self.record = record
        self.converter = None  # the Convert tab, set by the window
        self.copies: dict[str, object] = {}  # queue item id -> its viewing-copy job on the Convert tab
        self.copy_counts = [0, 0]  # done, failed in the current run of viewing copies
        self.backup_thread: threading.Thread | None = None
        self.backup_counts = [0, 0]
        self._cancel_backup = False
        self.choose_folder = lambda start: QFileDialog.getExistingDirectory(
            self, "Choose the backup drive or folder", start
        )
        self.batch: BatchSession | None = None
        self.current: str | None = None  # id of the queue item whose name is in the Record tab
        self.ask_text = lambda title, label, value="": QInputDialog.getText(self, title, label, text=value)

        self.list = QListWidget()
        self.list.setAccessibleName("Tape queue")
        self.list.setWordWrap(True)
        self.names = QLineEdit()
        self.names.setPlaceholderText("Tape names, separated by commas (leave empty for the next number)")
        self.names.setAccessibleName("Tape names to add")
        self.names.returnPressed.connect(self.add_names)
        self.count = QSpinBox()
        self.count.setRange(1, 99)
        self.count.setAccessibleName("How many numbered tapes to add")
        add_row = QHBoxLayout()
        add_row.addWidget(self.names, 1)
        add_row.addWidget(self.button("Add", "Add these tapes to the queue", self.add_names))
        add_row.addWidget(self.count)
        add_row.addWidget(
            self.button("Add numbered", "Add this many tapes named Tape-001, Tape-002…", self.add_numbered)
        )

        row = QHBoxLayout()
        for text, tip, action in (
            ("Use for next recording", "Put the selected tape's name on the Record tab", self.use_selected),
            ("Move up", "Record this tape earlier", lambda: self.move(-1)),
            ("Move down", "Record this tape later", lambda: self.move(1)),
            ("Rename…", "Change the tape's name", self.rename),
            ("Add another part", "This tape continues in a second recording", self.add_part),
            ("Remove", "Take the tape off the queue (recordings are not affected)", self.remove),
            ("Clear finished", "Take fully finished tapes off the list", self.clear_finished),
        ):
            row.addWidget(self.button(text, tip, action))
        row.addStretch()

        after = QHBoxLayout()
        self.backup_button = self.button(
            "Back up recorded tapes…",
            "Copy every recorded tape that has no backup yet to another drive, and verify each copy",
            self.start_backup,
        )
        self.stop_backup_button = self.button(
            "Stop backup", "Stop after removing the partly written file", self.stop_backup
        )
        self.stop_backup_button.setVisible(False)
        self.copies_button = self.button(
            "Make viewing copies",
            "Queue a viewing copy of every recorded tape that has none yet, with the Convert tab's settings",
            self.start_copies,
        )
        for widget in (self.backup_button, self.stop_backup_button, self.copies_button):
            after.addWidget(widget)
        after.addStretch()
        self.backup_step.connect(self.apply_backup_step)
        self.backup_progress.connect(lambda text: self.say(text))
        self.backup_ended.connect(self.backup_done)
        self.copy_timer = QTimer(self)
        self.copy_timer.setInterval(1000)
        self.copy_timer.timeout.connect(self.poll_copies)

        self.auto = QCheckBox("Fill in the next tape's name after each recording")
        self.auto.setChecked(True)
        self.inputs: dict[str, QLineEdit] = {}
        form = QFormLayout()
        for name, label, hint in TEMPLATE_FIELDS:
            box = QLineEdit()
            box.setPlaceholderText(hint)
            box.setAccessibleName(label)
            box.editingFinished.connect(self.save_template)
            self.inputs[name] = box
            form.addRow(label, box)
        details = QGroupBox("Details added to every tape in this queue")
        details.setLayout(form)
        self.summary = QLabel("")
        self.summary.setWordWrap(True)
        self.summary.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        side = QVBoxLayout()
        side.addWidget(details)
        side.addWidget(self.auto)
        side.addWidget(QLabel("<b>This session</b>"))
        side.addWidget(self.summary, 1)

        left = QVBoxLayout()
        left.addLayout(add_row)
        left.addWidget(self.list, 1)
        left.addLayout(row)
        left.addLayout(after)
        top = QHBoxLayout()
        top.addLayout(left, 3)
        top.addLayout(side, 2)
        layout = QVBoxLayout(self)
        layout.addLayout(top, 1)
        layout.addWidget(self.status)

        record.recorded.connect(self.recording_finished)
        if hasattr(record, "saved"):  # The queue moves on when the file is finished, not when its check ends.
            record.saved.connect(self.recording_saved)
        bridge = getattr(record, "bridge", None)
        if bridge is not None:
            bridge.phase.connect(self.phase_changed)
        self.refresh()

    def button(self, text: str, tip: str, action) -> QPushButton:
        button = QPushButton(text)
        button.setToolTip(tip)
        button.clicked.connect(lambda: action())
        return button

    # ----------------------------------------------------------------- queue
    def session(self) -> BatchSession | None:
        """The queue for the current library folder (created on first use, never the folder itself)."""
        root = Path(self.record.root)
        if self.batch is None or Path(self.batch.root) != root:
            if not root.is_dir():
                try:
                    root.mkdir(parents=True, exist_ok=True)
                except OSError as error:
                    self.say(f"The recordings folder cannot be used: {error}", error=True)
                    return None
            self.batch = BatchSession(root)
            if self.batch.load_problem:
                self.say(f"The saved queue was damaged and has been set aside: {self.batch.load_problem}", error=True)
            fields_ = self.batch.templates.get(TEMPLATE, {})
            for name, box in self.inputs.items():
                if name in fields_:  # keep anything typed before the queue was first opened
                    value = fields_[name]
                    box.setText(", ".join(value) if isinstance(value, list) else str(value))
        return self.batch

    def refresh(self) -> None:
        batch = self.session() if Path(self.record.root).is_dir() else self.batch
        selected = self.selected_id()
        self.list.clear()
        if batch is None:
            self.summary.setText("Add the tapes you are about to digitise.")
            return
        for item in batch.items:
            line = STATES.get(item.state, item.state)
            if item.part > 1 or len(batch.parts_of(item.tape_id)) > 1:
                line += f"  ·  part {item.part}"
            if item.state == "recorded":
                if item.stopped_early:
                    line += "  ·  stopped early"
                steps = ((item.verification, "checks"), (item.conversion, "copy"), (item.backup, "backup"))
                line += "".join(f"  ·  {label} {STEP_WORDS.get(state, state)}" for state, label in steps)
                for step, label in (("conversion", "Copy"), ("backup", "Backup")):
                    if getattr(item, step) == "failed" and item.notes.get(step):
                        line += f"\n{label}: {item.notes[step]}"
            if item.id == self.current and item.state == "queued":
                line += "  ·  ready on the Record tab"
            entry = QListWidgetItem(f"{item.name}\n{line}")
            entry.setData(Qt.ItemDataRole.UserRole, item.id)
            self.list.addItem(entry)
            if item.id == selected:
                self.list.setCurrentItem(entry)
        self.summary.setText(batch.summary()["text"] if batch.items else "Add the tapes you are about to digitise.")

    def selected_id(self) -> str | None:
        entry = self.list.currentItem()
        return entry.data(Qt.ItemDataRole.UserRole) if entry else None

    def selected(self) -> TapeItem | None:
        chosen = self.selected_id()
        return self.batch.item(chosen) if self.batch and chosen else None

    def change(self, action) -> bool:
        try:
            action()
        except (ValueError, KeyError) as error:
            self.refresh()  # part of the change may have been applied
            self.say(str(error).strip("'\""), error=True)
            return False
        self.say("")
        self.refresh()
        return True

    def add_names(self) -> None:
        batch = self.session()
        if batch is None:
            return
        names = [name.strip() for name in self.names.text().split(",") if name.strip()]
        added = self.change(lambda: batch.add_many(names) if names else batch.add())
        if added:
            self.names.clear()
        self.offer_next(quiet=not added)  # keep the explanation on screen when a name was refused

    def add_numbered(self) -> None:
        batch = self.session()
        if batch is not None and self.change(lambda: batch.add_numbered(self.count.value())):
            self.offer_next()

    def remove(self) -> None:
        item = self.selected()
        if item is None or self.batch is None:
            return
        if item.state == "recording":
            self.say("This tape is recording now.", error=True)
            return
        if self.change(lambda: self.batch.remove(item)) and item.id == self.current:
            self.current = None

    def rename(self) -> None:
        item = self.selected()
        if item is None or self.batch is None:
            return
        name, accepted = self.ask_text("Rename tape", "Tape name:", item.name)
        if accepted and name.strip():
            self.change(lambda: self.batch.rename(item, name.strip()))
            if item.id == self.current:
                self.record.tape.setText(item.name)

    def move(self, step: int) -> None:
        item = self.selected()
        if item is not None and self.batch is not None:
            position = self.batch.items.index(item) + step
            if 0 <= position < len(self.batch.items):
                self.change(lambda: self.batch.move(item, position))

    def add_part(self) -> None:
        item = self.selected()
        if item is None or self.batch is None:
            return
        made: list[str] = []
        if self.change(lambda: made.append(self.batch.prepare_part(item).item_id)) and not self.record.busy():
            self.use(self.batch.item(made[0]))

    def clear_finished(self) -> None:
        if self.batch is not None:
            self.change(self.batch.clear_finished)

    def save_template(self) -> None:
        batch = self.session()
        if batch is None:
            return
        values: dict[str, object] = {}
        for name, box in self.inputs.items():
            text = box.text().strip()
            if text:
                values[name] = [part.strip() for part in text.split(",") if part.strip()] if name == "tags" else text
        if values != batch.templates.get(TEMPLATE, {}):
            batch.save_template(TEMPLATE, values, default=True)

    # ------------------------------------------------- following the recorder
    def use_selected(self) -> None:
        item = self.selected()
        if item is None:
            return
        if item.state not in ("queued", "interrupted"):
            self.say("This tape has already been recorded. Use Add another part to continue it.", error=True)
            return
        self.use(item)

    def use(self, item: TapeItem, quiet: bool = False) -> None:
        if self.record.busy():
            self.say("A recording is running; the next tape will be filled in when it finishes.")
            return
        self.current = item.id
        self.record.tape.setText(item.name)
        message = self.status.text()
        self.refresh()
        self.say(
            message if quiet else f"{item.name} is ready on the Record tab. Load the tape and press Record there.",
            quiet,
        )

    def offer_next(self, quiet: bool = False) -> None:
        """Put the first waiting tape on the Record tab if nothing is lined up there."""
        if self.batch is None or self.record.busy():
            return
        current = next((i for i in self.batch.items if i.id == self.current and i.state == "queued"), None)
        waiting = self.batch.queued()
        if current is None and waiting and not self.record.tape.text().strip():
            self.use(waiting[0], quiet)

    def phase_changed(self, phase: str) -> None:
        if phase != "recording" or self.batch is None or self.current is None:
            return
        try:
            item = self.batch.item(self.current)
        except (KeyError, ValueError):
            self.current = None
            return
        output = getattr(self.record, "output", None)
        if (
            output is None
            or self.record.tape.text().strip() != item.name
            or item.state not in ("queued", "interrupted")
        ):
            self.current = None  # the person recorded something else; leave the queue alone
            return
        self.batch.mark_started(item, output)
        self.refresh()

    def recording_saved(self, folder: str) -> None:
        """The recording's file is finished and its check has yet to end: the next tape can be set up now."""
        self._finish(folder, None)

    def recording_finished(self, folder: str, passed: bool) -> None:
        """The check of a recording ended (or it never produced a file to check)."""
        batch = self.batch
        if batch is None:
            return
        item = next((i for i in batch.items if i.folder == str(folder)), None)
        if item is not None and item.state == "recorded":  # Already moved on at the save: only the check is new.
            batch.set_step(item, "verification", "done" if passed else "failed")
            self.refresh()
            return
        self._finish(folder, passed)

    def _finish(self, folder: str, passed: bool | None) -> None:
        batch = self.batch
        if batch is None:
            return
        item = next((i for i in batch.items if i.state == "recording" and i.folder == str(folder)), None)
        if item is None:
            return
        session = load_session(folder)
        seconds = session.report.get("capture_seconds") if isinstance(session.report, dict) else None
        try:
            started = (Path(folder) / "master.mkv").stat().st_size > 0
        except OSError:
            started = False
        if not started:
            batch.mark_interrupted(item, "the recording did not start")
        elif session.state.recording in (RecordingState.INTERRUPTED, RecordingState.RECOVERED):
            batch.mark_interrupted(item, "the recording did not finish normally")
        else:
            early = session.state.recording is RecordingState.STOPPED_EARLY
            batch.mark_recorded(item, seconds if isinstance(seconds, (int, float)) else None, early, folder)
            if passed is None:
                checks = getattr(self.record, "checks", None)
                checking = checks is not None and any(Path(path) == Path(folder) for path in checks.unfinished())
                if checking:
                    batch.set_step(item, "verification", "running")
            else:
                batch.set_step(item, "verification", "done" if passed else "failed")
        if started:
            self.write_details(item, Path(folder))
        self.current = None
        self.refresh()
        if not started:
            self.say(f"“{item.name}” did not start recording. The Record tab says why.", error=True)
        elif self.auto.isChecked() and batch.queued():
            self.record.tape.clear()
            self.use(batch.queued()[0])
        elif not batch.queued():
            self.say("That was the last tape in the queue.")

    def write_details(self, item: TapeItem, folder: Path) -> None:
        """Add the queued details (template, tape identity, parts) to the recording's tape.json."""
        if self.batch is None:
            return
        try:
            details = self.batch.apply_template(item.template or self.batch.default_template, item.metadata)
            details.update(self.batch.part_metadata(item, folder.name))
            tape = load_tape(folder)
            known = {f.name for f in fields(TapeMetadata)}
            for key, value in details.items():
                if key in known and value not in (None, "", []):
                    setattr(tape, key, value)
            if len(self.batch.parts_of(item.tape_id)) < 2:
                tape.part, tape.related_parts = None, []
            save_tape(folder, tape)
            for other in self.batch.parts_of(item.tape_id):  # keep every part's list of parts in step
                if other is not item and other.folder and Path(other.folder).is_dir():
                    sibling = load_tape(other.folder)
                    sibling.part = other.part
                    sibling.related_parts = self.batch.part_metadata(other)["related_parts"]
                    save_tape(other.folder, sibling)
        except (OSError, ValueError, KeyError) as error:
            log.warning("Could not write tape details for %s: %s", folder, error)
            self.say(f"The tape details could not be saved for {folder.name}: {error}", error=True)

    # ------------------------------------------------------- after recording
    def set_converter(self, converter) -> None:
        """``converter`` is the Convert tab: ``queue_recording(folder, start)`` and its list of jobs."""
        self.converter = converter

    def start_backup(self) -> None:
        batch = self.session()
        if batch is None or self.backup_thread is not None:
            return
        if self.record.busy():
            self.say("A recording is in progress. Backups wait until it has finished.", error=True)
            return
        if not batch.plan_backup("", retry_failed=True):
            self.say("Every recorded tape in the queue is already backed up.")
            return
        settings = getattr(self.record, "settings", None)
        start = str(settings.value("backup_root", "") or "") if settings is not None else ""
        chosen = self.choose_folder(start)
        if not chosen:
            return
        destination = Path(chosen)
        if settings is not None:
            settings.setValue("backup_root", str(destination))
        jobs = batch.plan_backup(destination, retry_failed=True)
        self._cancel_backup = False
        self.backup_counts = [0, 0]
        self.backup_button.setEnabled(False)
        self.stop_backup_button.setVisible(True)
        self.backup_thread = threading.Thread(target=self.run_backup, args=(jobs, destination), daemon=True)
        self.backup_thread.start()

    def stop_backup(self) -> None:
        self._cancel_backup = True

    def run_backup(self, jobs: list[dict], destination: Path) -> None:
        """Worker thread: one tape at a time.  The queue itself is only changed on the window's thread."""

        def stop() -> bool:
            return self._cancel_backup or self.record.busy()

        ending = ""
        for number, job in enumerate(jobs, 1):
            if stop():
                ending = "recording" if not self._cancel_backup else "stopped"
                break
            folder, name = Path(job["session"]), job["name"]
            label = f"Backing up {number} of {len(jobs)}: {name}"
            self.backup_step.emit(job["item_id"], "running", "")
            self.backup_progress.emit(label + "…")
            try:
                total = max(1, archive.total_bytes(folder) * 2)  # read once here and once back from the backup
            except Exception:  # noqa: BLE001 - recordings from before checksums have no size list yet
                total = 0
            done, shown = 0, -1

            def count(size: int, total=total, label=label):
                nonlocal done, shown
                done += size
                percent = min(99, done * 100 // total) if total else -1
                if percent != shown and percent >= 0:
                    shown = percent
                    self.backup_progress.emit(f"{label}… {percent}%")

            try:
                if not job["master_exists"]:
                    raise FileNotFoundError("the master file is missing")
                colour, message = backup_job(folder, destination, count, stop)
                ok = message.startswith("✔")
                self.backup_step.emit(job["item_id"], "done" if ok else "failed", "" if ok else message.lstrip("✘ "))
            except archive.Cancelled:
                self.backup_step.emit(job["item_id"], "pending", "")
                ending = "recording" if not self._cancel_backup else "stopped"
                break
            except Exception as error:  # noqa: BLE001 - one tape's failure must not stop the others
                log.warning("Backup of %s failed: %s", folder, error)
                self.backup_step.emit(job["item_id"], "failed", backup_failure(error))
        self.backup_ended.emit(ending)

    def apply_backup_step(self, item_id: str, state: str, detail: str) -> None:
        if self.batch is None:
            return
        try:
            self.batch.set_step(item_id, "backup", state, detail)
        except (KeyError, ValueError):
            return  # the tape was taken off the queue meanwhile
        if state == "done":
            self.backup_counts[0] += 1
        elif state == "failed":
            self.backup_counts[1] += 1
        message = self.status.text()
        self.refresh()
        self.say(message)

    def backup_done(self, ending: str) -> None:
        thread, self.backup_thread = self.backup_thread, None
        if thread is not None:
            thread.join(timeout=5)
        self.backup_button.setEnabled(True)
        self.stop_backup_button.setVisible(False)
        self.refresh()
        done, failed = self.backup_counts
        text = f"{done} tape{'s' if done != 1 else ''} backed up and verified."
        if failed:
            text += f" {failed} could not be backed up; the list shows why."
        if ending == "recording":
            text += " Stopped because a recording started; run it again afterwards for the rest."
        elif ending == "stopped":
            text += " Stopped; the rest are still waiting."
        self.say(text, error=bool(failed))
        if done or failed:
            self.batch_finished.emit("backup", done, failed)

    def start_copies(self) -> None:
        batch = self.session()
        converter = self.converter
        if batch is None:
            return
        if converter is None:
            self.say("Viewing copies are made on the Convert tab, which is not available.", error=True)
            return
        jobs = [job for job in batch.plan_conversion("", retry_failed=True) if job["item_id"] not in self.copies]
        if not jobs:
            self.say("Every recorded tape in the queue already has a viewing copy or is waiting for one.")
            return
        if not self.copies:
            self.copy_counts = [0, 0]
        queued = 0
        for job in jobs:
            if not job["master_exists"]:
                batch.set_step(job["item_id"], "conversion", "failed", "the master file is missing")
                continue
            made, reason = self.queue_copy(converter, Path(job["session"]))
            if made is None:
                batch.set_step(
                    job["item_id"],
                    "conversion",
                    "failed",
                    reason or "could not be queued; check the settings on Convert",
                )
                continue
            self.copies[job["item_id"]] = made
            batch.set_step(job["item_id"], "conversion", "running")
            queued += 1
        self.refresh()
        if queued:
            self.copy_timer.start()
            self.say(
                f"{queued} viewing cop{'ies' if queued != 1 else 'y'} queued on the Convert tab, "
                "using the settings shown there."
            )
        else:
            self.say("No viewing copy could be queued; the list shows why.", error=True)

    @staticmethod
    def converter_jobs(converter) -> list:
        jobs = converter.jobs
        return list(jobs() if callable(jobs) else jobs)

    @staticmethod
    def queue_copy(converter, folder: Path):
        """Queue one viewing copy with the Convert tab's current settings and the recording's own field
        order.  Returns ``(job, "")``, or ``(None, reason)`` when the tab refused it."""
        try:
            job, reason = converter.queue_recording(str(folder), start=True)
        except Exception as error:  # noqa: BLE001 - one tape's failure must not stop the others
            log.warning("Could not queue a viewing copy of %s: %s", folder, error)
            return None, str(error) or type(error).__name__
        return job, str(reason or "")

    def poll_copies(self) -> None:
        if self.batch is None or self.converter is None:
            self.copies.clear()
        else:
            jobs = self.converter_jobs(self.converter)
            for item_id, job in list(self.copies.items()):
                state = copy_state(job, jobs)
                if state == "waiting":
                    continue
                del self.copies[item_id]
                try:
                    if state == "gone":
                        self.batch.set_step(item_id, "conversion", "pending")
                    else:
                        detail = "" if state == "done" else "the conversion failed; see the Convert tab"
                        self.batch.set_step(item_id, "conversion", state, detail)
                        self.copy_counts[state == "failed"] += 1
                except (KeyError, ValueError):
                    pass  # the tape was taken off the queue meanwhile
            self.refresh()
        if not self.copies:
            self.copy_timer.stop()
            done, failed = self.copy_counts
            if done or failed:
                self.say(
                    f"Viewing copies finished for {done} tape{'s' if done != 1 else ''}."
                    + (f" {failed} failed; see the Convert tab." if failed else ""),
                    error=bool(failed),
                )
                self.batch_finished.emit("conversion", done, failed)
            self.copy_counts = [0, 0]

    def busy(self) -> bool:
        return self.backup_thread is not None

    def shutdown(self) -> None:
        """Stop a running backup when the window closes; the partly written file is removed by the job."""
        self._cancel_backup = True
        self.copy_timer.stop()
        if self.backup_thread is not None:
            self.backup_thread.join(timeout=10)

    def say(self, text: str, error: bool = False) -> None:
        self.status.setStyleSheet("color:#ffa726;" if error else "")
        self.status.setText(text)
