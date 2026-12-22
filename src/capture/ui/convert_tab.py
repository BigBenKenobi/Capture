"""Convert tab: compress lossless tape masters with FFmpeg presets and a job queue."""

from dataclasses import asdict, dataclass, replace
import json
import logging
from pathlib import Path
import re
import subprocess
import time

from .. import __version__
from ..metadata import schema
from ..metadata.atomic import read_json, write_json_atomic, write_text_atomic

log = logging.getLogger("capture.convert")

# Each encoder: FFmpeg name, quality option, quality range, default, speed option and values.
ENCODERS = {
    "H.265 (x265)": dict(codec="libx265", quality="-crf", range=(14, 32), default=20,
                         speed="-preset", speeds=["fast", "medium", "slow", "slower"], speed_default="slow"),
    "H.265 (NVIDIA)": dict(codec="hevc_nvenc", quality="-cq", range=(14, 36), default=22,
                           speed="-preset", speeds=["p4", "p5", "p6", "p7"], speed_default="p6"),
    "H.264 (x264)": dict(codec="libx264", quality="-crf", range=(14, 30), default=18,
                         speed="-preset", speeds=["fast", "medium", "slow", "veryslow"], speed_default="slow"),
    "AV1 (SVT-AV1)": dict(codec="libsvtav1", quality="-crf", range=(18, 45), default=28,
                          speed="-preset", speeds=["8", "6", "4", "2"], speed_default="4"),
}
DEINTERLACE = {"50p (smooth motion, recommended)": "send_field", "25p": "send_frame", "Off (keep interlaced)": None}
DENOISE = {"Off": None, "Light": "hqdn3d=2:1.5:3:3", "Strong": "hqdn3d=4:3:6:4.5"}
AUDIO = {"AAC 192 kbps": ["-c:a", "aac", "-b:a", "192k"], "Opus 160 kbps": ["-c:a", "libopus", "-b:a", "160k"],
         "FLAC (lossless)": ["-c:a", "flac"]}
CONTAINERS = {"MP4": "mp4", "MKV": "mkv"}


@dataclass
class Settings:
    encoder: str = "H.265 (x265)"
    quality: int = 20
    speed: str = "slow"
    deinterlace: str = "50p (smooth motion, recommended)"
    field_order: str = "bff"
    crop_top: int = 0
    crop_bottom: int = 8   # VHS head-switching noise lives in the last few lines.
    crop_left: int = 0
    crop_right: int = 0
    denoise: str = "Off"
    audio: str = "AAC 192 kbps"
    container: str = "MP4"

    def to_json(self):
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, text):
        try:
            values = json.loads(text)
            return cls(**{key: value for key, value in values.items() if key in cls.__dataclass_fields__})
        except (TypeError, ValueError):
            return cls()


PRESETS = {
    "Archive H.265 (recommended)": Settings(),
    "Fast H.265 on NVIDIA": Settings(encoder="H.265 (NVIDIA)", quality=22, speed="p6"),
    "Compatible H.264": Settings(encoder="H.264 (x264)", quality=18, speed="slow"),
    "Small AV1": Settings(encoder="AV1 (SVT-AV1)", quality=30, speed="6", audio="Opus 160 kbps", container="MKV"),
}


def problems(settings):
    """Combinations FFmpeg or common players reject."""
    issues = []
    if settings.audio.startswith("FLAC") and settings.container == "MP4":
        issues.append("FLAC audio needs MKV.")
    for name in ("crop_top", "crop_bottom"):
        if getattr(settings, name) % 2:
            issues.append("Crop top and bottom by even line counts so the two fields stay in order.")
            break
    if not DEINTERLACE[settings.deinterlace] and ENCODERS[settings.encoder]["codec"] != "libx264":
        issues.append("Keeping video interlaced needs H.264 (x264).")
    if settings.crop_left % 2 or settings.crop_right % 2:
        issues.append("Crop left and right by even pixel counts.")
    return issues


def video_filter(settings):
    s = settings
    filters = []
    if s.crop_top or s.crop_bottom or s.crop_left or s.crop_right:
        filters.append(f"crop=iw-{s.crop_left + s.crop_right}:ih-{s.crop_top + s.crop_bottom}:"
                       f"{s.crop_left}:{s.crop_top}")
    mode = DEINTERLACE[s.deinterlace]
    if mode:
        filters.append(f"bwdif=mode={mode}:parity={s.field_order}:deint=all")
    else:
        filters.append(f"setfield={s.field_order}")  # The driver flags fields as progressive.
    if DENOISE[s.denoise]:
        filters.append(DENOISE[s.denoise])
    filters += ["setsar=16/15", "format=yuv420p"]
    return ",".join(filters)


def build_command(settings, source, output):
    s = settings
    encoder = ENCODERS[s.encoder]
    command = ["ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-loglevel", "error", "-progress", "pipe:1",
               "-n", "-i", str(source), "-map", "0:v:0", "-map", "0:a:0?", "-vf", video_filter(s),
               "-c:v", encoder["codec"], encoder["quality"], str(s.quality), encoder["speed"], s.speed]
    if encoder["codec"] == "hevc_nvenc":
        command += ["-rc", "vbr", "-b:v", "0"]
    if not DEINTERLACE[s.deinterlace]:
        command += ["-flags", "+ildct+ilme"]  # Interlaced coding; problems() allows x264 only.
    if encoder["codec"] in ("libx265", "hevc_nvenc") and s.container == "MP4":
        command += ["-tag:v", "hvc1"]  # Lets Apple and most TVs play H.265 in MP4.
    command += AUDIO[s.audio]
    if s.container == "MP4":
        command += ["-movflags", "+faststart"]
    command += [str(output)]
    return command


def output_path(source, name, settings):
    folder = Path(source).parent
    stem = re.sub(r"[^\w\- ]+", "", name).strip() or Path(source).stem
    path = folder / f"{stem}.{CONTAINERS[settings.container]}"
    number = 2
    while path.exists():
        path = folder / f"{stem} ({number}).{CONTAINERS[settings.container]}"
        number += 1
    return path


def detected_field_order(session):
    """The field order the post-capture idet check measured, if it is clear-cut."""
    try:
        counts = json.loads((Path(session) / "report.json").read_text())["master"]["field_order"]["idet_counts"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    top, bottom = counts.get("tff", 0), counts.get("bff", 0)
    if top + bottom < 25:
        return None
    return "bff" if bottom >= 4 * top else "tff" if top >= 4 * bottom else None


def tape_name(tape):
    """The tape's name from tape.json, or None when the file is missing or damaged."""
    document = read_json(tape)
    name = document.get("tape") if isinstance(document, dict) else None
    return name if isinstance(name, str) and name.strip() else None


def probe_duration(source):
    try:
        return float(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(source)],
            timeout=20, text=True).strip())
    except (subprocess.SubprocessError, ValueError, OSError):
        return 0.0


# ---------------------------------------------------------------- widget

try:
    from PySide6.QtCore import QProcess, Qt, QTimer
    from PySide6.QtGui import QImage, QPixmap
    from PySide6.QtWidgets import (
        QCheckBox, QComboBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QListWidget,
        QListWidgetItem, QMessageBox, QProgressBar, QPushButton, QSizePolicy, QSlider, QSpinBox, QVBoxLayout, QWidget,
    )
except ImportError:  # The command builders above stay usable without Qt.
    QWidget = object


class Picture(QLabel if QWidget is not object else object):
    """A 4:3 picture that rescales with its box instead of forcing the box to grow."""

    def __init__(self, text):
        super().__init__(text)
        self.picture = None
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumSize(240, 180)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.setStyleSheet("background: #000; color: #777; border-radius: 8px;")

    def show_picture(self, picture):
        self.picture = picture
        if picture is None:
            self.clear()
            self.setText("No picture")
        self.rescale()

    def rescale(self):
        if self.picture:
            self.setPixmap(self.picture.scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio,
                                               Qt.TransformationMode.SmoothTransformation))

    def resizeEvent(self, event):
        self.rescale()
        super().resizeEvent(event)


@dataclass
class Job:
    source: Path
    output: Path
    settings: Settings
    name: str
    state: str = "Waiting"
    progress: float = 0.0
    duration: float = 0.0
    eta: str = ""


class ConvertTab(QWidget):
    def __init__(self, settings_store, library_root):
        super().__init__()
        self.store = settings_store
        self.library_root = library_root
        self.jobs = []
        self.process = None
        self.current = None
        self.source = None
        self.source_name = ""
        self.loading = False

        # -- source
        self.source_label = QLabel("No master chosen.")
        self.source_label.setWordWrap(True)
        pick = QPushButton("Choose master…")
        pick.clicked.connect(self.pick_source)
        source_box = QGroupBox("Source")
        source_layout = QHBoxLayout(source_box)
        source_layout.addWidget(self.source_label, 1)
        source_layout.addWidget(pick)

        # -- settings
        self.preset = QComboBox()
        self.preset.addItems([*PRESETS, "Custom"])
        self.preset.currentTextChanged.connect(self.apply_preset)
        self.encoder = QComboBox()
        self.encoder.addItems(ENCODERS)
        self.encoder.currentTextChanged.connect(self.encoder_changed)
        self.quality = QSlider(Qt.Orientation.Horizontal)
        self.quality.setInvertedAppearance(True)
        self.quality_label = QLabel()
        self.quality.valueChanged.connect(self.quality_changed)
        self.speed = QComboBox()
        self.deinterlace = QComboBox()
        self.deinterlace.addItems(DEINTERLACE)
        self.field = QComboBox()
        self.field.addItem("Bottom field first (BFF)", "bff")
        self.field.addItem("Top field first (TFF)", "tff")
        self.crops = {side: QSpinBox(minimum=0, maximum=64, singleStep=2)
                      for side in ("top", "bottom", "left", "right")}
        for box in self.crops.values():
            box.setFixedWidth(40)
            box.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.denoise = QComboBox()
        self.denoise.addItems(DENOISE)
        self.audio = QComboBox()
        self.audio.addItems(AUDIO)
        self.container = QComboBox()
        self.container.addItems(CONTAINERS)

        form = QFormLayout()
        form.addRow("Preset", self.preset)
        form.addRow("Video", self.encoder)
        quality_row = QHBoxLayout()
        quality_row.addWidget(self.quality, 1)
        quality_row.addWidget(self.quality_label)
        form.addRow("Quality", quality_row)
        form.addRow("Speed", self.speed)
        form.addRow("Deinterlace", self.deinterlace)
        form.addRow("Field order", self.field)
        crop_row = QHBoxLayout()
        for side, box in self.crops.items():
            crop_row.addWidget(QLabel(side.capitalize()))
            crop_row.addWidget(box)
        crop_row.addStretch()
        form.addRow("Crop (px)", crop_row)
        form.addRow("Denoise", self.denoise)
        form.addRow("Audio", self.audio)
        form.addRow("Container", self.container)
        self.warning = QLabel()
        self.warning.setStyleSheet("color: #ef5350")
        self.warning.setWordWrap(True)
        form.addRow(self.warning)

        for widget in (self.speed, self.deinterlace, self.field, self.denoise, self.audio, self.container):
            widget.currentIndexChanged.connect(self.changed)
        for box in self.crops.values():
            box.valueChanged.connect(self.changed)

        self.auto = QCheckBox("Convert automatically after each good recording")
        self.auto.setChecked(self.store.value("auto_convert", "true") == "true")
        self.auto.toggled.connect(lambda on: self.store.setValue("auto_convert", "true" if on else "false"))

        add = QPushButton("Add to queue")
        add.setObjectName("primary")
        add.setMinimumHeight(40)
        add.clicked.connect(self.add_current)
        settings_box = QGroupBox("Settings")
        settings_layout = QVBoxLayout(settings_box)
        settings_layout.addLayout(form)
        settings_layout.addWidget(self.auto)
        settings_layout.addWidget(add)

        # -- preview
        self.position = QSlider(Qt.Orientation.Horizontal)
        self.position.setRange(0, 1000)
        self.position.setValue(500)
        self.before = Picture("Before")
        self.after = Picture("After")
        self.preview_timer = QTimer(self, singleShot=True, interval=400)
        self.preview_timer.timeout.connect(self.render_preview)
        self.position.valueChanged.connect(lambda: self.preview_timer.start())
        preview_box = QGroupBox("Preview frame")
        preview_layout = QVBoxLayout(preview_box)
        pictures = QHBoxLayout()
        pictures.addWidget(self.before)
        pictures.addWidget(self.after)
        preview_layout.addLayout(pictures)
        preview_layout.addWidget(self.position)

        # -- queue
        self.queue = QListWidget()
        self.progress = QProgressBar()
        self.progress.setFormat("%p%")
        self.queue_status = QLabel("Queue empty.")
        self.start = QPushButton("Start queue")
        self.start.setObjectName("primary")
        self.start.clicked.connect(self.toggle_queue)
        remove = QPushButton("Remove")
        remove.clicked.connect(self.remove_selected)
        queue_box = QGroupBox("Queue")
        queue_layout = QVBoxLayout(queue_box)
        queue_layout.addWidget(self.queue)
        queue_layout.addWidget(self.queue_status)
        queue_layout.addWidget(self.progress)
        queue_buttons = QHBoxLayout()
        queue_buttons.addWidget(self.start)
        queue_buttons.addWidget(remove)
        queue_buttons.addStretch()
        queue_layout.addLayout(queue_buttons)

        left = QVBoxLayout()
        left.addWidget(source_box)
        left.addWidget(preview_box, 1)
        left.addWidget(queue_box, 1)
        layout = QHBoxLayout(self)
        layout.addLayout(left, 1)
        side = QWidget()
        side.setLayout(QVBoxLayout())
        side.layout().addWidget(settings_box)
        side.layout().addStretch()
        side.setFixedWidth(460)
        layout.addWidget(side)

        self.show_settings(Settings.from_json(self.store.value("convert_settings", Settings().to_json())))
        self.preset.setCurrentText(self.store.value("convert_preset", "Archive H.265 (recommended)"))
        self.running = False

    # -- settings <-> widgets
    def show_settings(self, s):
        self.loading = True
        self.encoder.setCurrentText(s.encoder)
        self.encoder_changed(s.encoder, keep=True)
        self.quality.setValue(s.quality)
        self.speed.setCurrentText(s.speed)
        self.deinterlace.setCurrentText(s.deinterlace)
        self.field.setCurrentIndex(self.field.findData(s.field_order))
        for side, box in self.crops.items():
            box.setValue(getattr(s, f"crop_{side}"))
        self.denoise.setCurrentText(s.denoise)
        self.audio.setCurrentText(s.audio)
        self.container.setCurrentText(s.container)
        self.loading = False
        self.changed()

    def current_settings(self):
        return Settings(encoder=self.encoder.currentText(), quality=self.quality.value(),
                        speed=self.speed.currentText(), deinterlace=self.deinterlace.currentText(),
                        field_order=self.field.currentData(),
                        **{f"crop_{side}": box.value() for side, box in self.crops.items()},
                        denoise=self.denoise.currentText(), audio=self.audio.currentText(),
                        container=self.container.currentText())

    def apply_preset(self, name):
        if name in PRESETS and not self.loading:
            # Field order belongs to the tape, not the preset.
            self.show_settings(replace(PRESETS[name], field_order=self.field.currentData() or "bff"))
        self.store.setValue("convert_preset", name)

    def encoder_changed(self, name, keep=False):
        encoder = ENCODERS[name]
        self.loading, was = True, self.loading
        self.quality.setRange(*encoder["range"])
        self.speed.clear()
        self.speed.addItems(encoder["speeds"])
        if not keep:
            self.quality.setValue(encoder["default"])
            self.speed.setCurrentText(encoder["speed_default"])
        self.loading = was
        self.changed()

    def quality_changed(self, value):
        low, high = self.quality.minimum(), self.quality.maximum()
        hint = "best" if value <= low + (high - low) * 0.25 else "high" if value <= low + (high - low) * 0.5 else \
            "medium" if value <= low + (high - low) * 0.75 else "small file"
        self.quality_label.setText(f"{value} · {hint}")
        self.changed()

    def changed(self, *_):
        if self.loading:
            return
        settings = self.current_settings()
        matching = next((name for name, preset in PRESETS.items()
                         if replace(preset, field_order=settings.field_order) == settings), "Custom")
        if self.preset.currentText() != matching:
            self.loading = True
            self.preset.setCurrentText(matching)
            self.loading = False
        self.store.setValue("convert_settings", settings.to_json())
        self.warning.setText(" ".join(problems(settings)))
        self.preview_timer.start()

    # -- source and preview
    def pick_source(self):
        chosen, _ = QFileDialog.getOpenFileName(self, "Choose a master", str(self.library_root()),
                                                "Video (*.mkv *.mp4 *.avi *.mov)")
        if chosen:
            self.set_source(Path(chosen))

    def set_source(self, path, name=None):
        self.source = Path(path)
        tape = self.source.parent / "tape.json"
        if name is None and tape.exists():
            name = tape_name(tape)
        self.source_name = name or self.source.parent.name
        self.duration = probe_duration(self.source)
        minutes = self.duration / 60
        order = detected_field_order(self.source.parent)
        if order:
            self.field.setCurrentIndex(self.field.findData(order))
        self.source_label.setText(f"<b>{self.source_name}</b> · {minutes:.0f} min · "
                                  f"{self.source.parent.name}/{self.source.name}"
                                  f"{' · fields ' + order.upper() + ' (detected)' if order else ''}")
        self.source_label.setToolTip(str(self.source))
        self.preview_timer.start()

    def frame(self, filters):
        position = self.duration * self.position.value() / 1000 if self.duration else 0
        try:
            data = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{position:.2f}", "-i", str(self.source),
                                   "-frames:v", "1", "-vf", f"{filters},scale=480:360,format=rgb24",
                                   "-f", "rawvideo", "-"], capture_output=True, timeout=20, check=True).stdout
        except (subprocess.SubprocessError, OSError):
            return None
        if len(data) < 480 * 360 * 3:
            return None
        return QPixmap.fromImage(QImage(data[:480 * 360 * 3], 480, 360, 480 * 3, QImage.Format.Format_RGB888).copy())

    def render_preview(self):
        if not self.source:
            return
        settings = self.current_settings()
        before = self.frame("setsar=1")
        after = self.frame(video_filter(settings).replace(",format=yuv420p", "") + ",setsar=1")
        self.before.show_picture(before)
        self.after.show_picture(after)

    # -- queue
    def add_current(self):
        if not self.source:
            QMessageBox.information(self, "No master", "Choose a master first.")
            return
        self.add(self.source, self.source_name, self.current_settings())

    def add(self, source, name, settings, start=False):
        issues = problems(settings)
        if issues:
            QMessageBox.warning(self, "Check settings", " ".join(issues))
            return
        reserved = {job.output for job in self.jobs}
        output = output_path(source, name, settings)
        number = 2
        while output in reserved:
            output = output.with_name(f"{output.stem} ({number}){output.suffix}")
            number += 1
        job = Job(Path(source), output, settings, name, duration=probe_duration(source))
        self.jobs.append(job)
        self.refresh_queue()
        if start and not self.running:
            self.toggle_queue()

    def recorded(self, path, passed):
        if passed and self.auto.isChecked():
            master = Path(path) / "master.mkv"
            tape = Path(path) / "tape.json"
            name = tape_name(tape) or Path(path).name
            settings = self.current_settings()
            settings = replace(settings, field_order=detected_field_order(path) or settings.field_order)
            self.add(master, name, settings, start=True)

    def remove_selected(self):
        row = self.queue.currentRow()
        if 0 <= row < len(self.jobs) and self.jobs[row] is not self.current:
            del self.jobs[row]
            self.refresh_queue()

    def refresh_queue(self):
        self.queue.clear()
        for job in self.jobs:
            detail = f"{job.progress:.0f}%{' · ' + job.eta if job.eta else ''}" if job.state == "Converting" else job.state
            item = QListWidgetItem(f"{job.name}  →  {job.output.name}   [{job.settings.encoder}, q{job.settings.quality}]   {detail}")
            self.queue.addItem(item)
        waiting = sum(job.state == "Waiting" for job in self.jobs)
        self.queue_status.setText(f"{waiting} waiting." if waiting else "Queue empty." if not self.jobs else "All done.")
        self.start.setText("Stop" if self.running else "Start queue")

    def toggle_queue(self):
        if self.running:
            self.running = False
            if self.process:
                self.process.kill()
            return
        self.running = True
        self.next_job()

    def next_job(self):
        self.current = next((job for job in self.jobs if job.state == "Waiting"), None) if self.running else None
        if not self.current:
            self.running = False
            self.progress.setValue(0)
            self.refresh_queue()
            return
        job = self.current
        job.state, job.started = "Converting", None
        command = build_command(job.settings, job.source, job.output)
        write_json_atomic(job.output.parent / f"{job.output.stem}.convert.json", schema.stamp(schema.RECIPE, {
            "command": command, "settings": asdict(job.settings), "source": str(job.source),
            "application_version": __version__}))
        self.process = QProcess(self)
        self.process.setProgram(command[0])
        self.process.setArguments(command[1:])
        self.process.readyReadStandardOutput.connect(self.read_progress)
        self.process.finished.connect(self.job_finished)
        self.clock = time.monotonic
        job.started = self.clock()
        # Only ever remove an output this job created; FFmpeg's -n refuses to overwrite.
        job.created_output = not job.output.exists()
        job.command = command
        log.info("Conversion started: %s -> %s", job.source, job.output)
        self.process.start()
        self.refresh_queue()

    def read_progress(self):
        job = self.current
        text = bytes(self.process.readAllStandardOutput()).decode(errors="replace")
        times = re.findall(r"out_time_us=(\d+)", text)
        if job and times and job.duration:
            done = int(times[-1]) / 1e6
            job.progress = min(100.0, done / job.duration * 100)
            spent = self.clock() - job.started
            if done > 5 and spent > 3:
                remaining = spent * (job.duration - done) / done
                job.eta = f"{int(remaining // 3600)}:{int(remaining // 60 % 60):02d}:{int(remaining % 60):02d} left " \
                          f"({done / spent:.1f}× speed)"
            self.progress.setValue(int(job.progress))
            self.refresh_queue()

    def job_finished(self, code, status):
        job = self.current
        error = bytes(self.process.readAllStandardError()).decode(errors="replace").strip()
        outcome = ("completed" if code == 0 and status == QProcess.ExitStatus.NormalExit
                   else "cancelled" if not self.running else "failed")
        self.write_job_log(job, outcome, code, error)
        if code == 0 and status == QProcess.ExitStatus.NormalExit:
            job.state, job.progress = "Done", 100
        elif not self.running:
            job.state, job.progress = "Waiting", 0  # Start queue redoes it.
            if getattr(job, "created_output", False):
                job.output.unlink(missing_ok=True)
        else:
            job.state = "Failed: " + (error.splitlines()[-1] if error else f"exit {code}")
            if getattr(job, "created_output", False):
                job.output.unlink(missing_ok=True)
        job.eta = ""
        self.process = None
        self.current = None
        self.next_job()

    def write_job_log(self, job, outcome, code, error):
        """Keep each conversion's command and FFmpeg messages beside its recipe, even when it fails."""
        path = job.output.parent / f"{job.output.stem}.convert.log"
        (log.info if outcome == "completed" else log.warning)(
            "Conversion %s: %s (exit %s)%s", outcome, job.output, code,
            f" — {error.splitlines()[-1]}" if error and outcome == "failed" else "")
        try:
            write_text_atomic(path, "\n".join([
                f"Capture {__version__} conversion log", f"Finished: {time.strftime('%Y-%m-%dT%H:%M:%S%z')}",
                f"Source: {job.source}", f"Output: {job.output}", f"Outcome: {outcome} (exit code {code})",
                "Command: " + " ".join(map(str, getattr(job, "command", []))), "", "FFmpeg messages:", error, ""]))
        except OSError as failure:
            log.warning("Could not write %s: %s", path, failure)

    def busy(self):
        return self.running

    def shutdown(self):
        self.running = False
        if self.process:
            self.process.kill()
            self.process.waitForFinished(3000)
