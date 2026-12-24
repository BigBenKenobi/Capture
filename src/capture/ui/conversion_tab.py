"""Convert tab: export profiles, restoration controls, previews and the persistent queue.

The tab is a thin layer over :mod:`capture.conversion` and
:mod:`capture.restoration`.  Every control maps onto one field of a
:class:`~capture.conversion.recipe.Recipe`; the recipe decides what is valid
and the queue worker does the converting, so nothing here builds an FFmpeg
command or touches a master.
"""

from __future__ import annotations

import json
import logging
import subprocess
import tempfile
import threading
from dataclasses import dataclass, replace
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from capture.conversion import preview
from capture.conversion.command import ConversionError, SourceProbe, probe_source
from capture.conversion.jobqueue import CANCELLED, DONE, FAILED, RUNNING, WAITING, ConversionQueue, Job, QueueError
from capture.conversion.profiles import DEFAULT_PROFILE, PROFILES, matching_profile, recipe_for
from capture.conversion.recipe import AUDIO_ENCODERS, CONTAINERS, VIDEO_ENCODERS, Recipe, RecipeError
from capture.conversion.runner import QueueWorker, RunnerSettings
from capture.diagnostics.logs import diagnostics_dir
from capture.restoration import audio as audio_settings
from capture.restoration import video as video_settings
from capture.restoration.analysis import clipping_report, measure_levels
from capture.restoration.audio import CHANNEL_MODES, AudioRestoration
from capture.restoration.deinterlace import METHOD_TITLES, QTGMC_PRESETS
from capture.restoration.presets import PresetStore

log = logging.getLogger("capture.convert")

STATE_TEXT = {WAITING: "Waiting", RUNNING: "Converting", DONE: "Done", FAILED: "Failed", CANCELLED: "Cancelled"}
PREVIEW_MODES = {"Before and after": "pair", "Split screen": "split"}
FIELD_CHOICES = (("From this recording", "auto"), ("Top field first (TFF)", "tff"), ("Bottom field first (BFF)", "bff"))


@dataclass(frozen=True)
class Control:
    """One setting on screen: where it lives in the recipe and how it is edited."""

    path: str
    label: str
    kind: str  # int | float | bool | choice
    low: float = 0.0
    high: float = 0.0
    step: float = 1.0
    suffix: str = ""
    choices: tuple = ()
    tip: str = ""


def _choices(mapping) -> tuple:
    return tuple((value["title"] if isinstance(value, dict) else value, key) for key, value in mapping.items())


V, A = "video_restoration", "audio_restoration"
OUTPUT_CONTROLS = (
    Control("video.codec", "Video", "choice", choices=_choices(VIDEO_ENCODERS)),
    Control("video.quality", "Quality", "int", 0, 51, 1, tip="Lower is better quality and a bigger file."),
    Control("video.speed", "Speed", "choice"),
    Control(
        "video.pix_fmt",
        "Pixel format",
        "choice",
        choices=(
            ("8-bit 4:2:0 (plays everywhere)", "yuv420p"),
            ("10-bit 4:2:0", "yuv420p10le"),
            ("8-bit 4:2:2", "yuv422p"),
            ("10-bit 4:2:2", "yuv422p10le"),
        ),
    ),
    Control("video.square_pixels", "Square pixels (768x576 for 4:3)", "bool"),
    Control(
        "video.scale_height",
        "Resize",
        "choice",
        choices=(("Keep size", None), ("720 lines", 720), ("1080 lines", 1080)),
    ),
    Control(
        "video.colour",
        "Colour",
        "choice",
        choices=(("Keep the tape's colour system", "source"), ("Convert to BT.709", "bt709")),
    ),
    Control("audio.codec", "Audio", "choice", choices=_choices(AUDIO_ENCODERS)),
    Control("audio.bitrate_kbps", "Audio bitrate", "int", 64, 320, 16, " kbps"),
    Control("container", "Container", "choice", choices=_choices(CONTAINERS)),
    Control("deinterlace.method", "Deinterlace", "choice", choices=_choices(METHOD_TITLES)),
    Control(
        "deinterlace.rate",
        "Frame rate",
        "choice",
        choices=(("Double: 50p, smooth motion", "double"), ("Single: 25p", "single")),
    ),
    Control(
        "deinterlace.qtgmc_preset", "QTGMC preset", "choice", choices=tuple((name, name) for name in QTGMC_PRESETS)
    ),
)
# (group title, reset name, restoration attribute, controls)
PICTURE_GROUPS = (
    (
        "Crop",
        "crop",
        V,
        tuple(
            Control(f"{V}.crop.{side}", side.capitalize(), "int", 0, 128, 2, " px")
            for side in video_settings.Edges.__dataclass_fields__
        ),
    ),
    (
        "Mask edges (head-switching noise)",
        "mask",
        V,
        (
            *(
                Control(f"{V}.mask.{side}", side.capitalize(), "int", 0, 64, 2, " px")
                for side in video_settings.Edges.__dataclass_fields__
            ),
            Control(f"{V}.border", "Border", "choice", choices=(("Black", "black"), ("Mirrored picture", "mirror"))),
        ),
    ),
    (
        "Chroma shift",
        "chroma_shift",
        V,
        (
            Control(f"{V}.chroma_shift.horizontal", "Right", "int", -16, 16, 1, tip="Negative moves colour left."),
            Control(f"{V}.chroma_shift.vertical", "Down", "int", -16, 16, 1, tip="Negative moves colour up."),
        ),
    ),
    (
        "Noise reduction",
        "denoise",
        V,
        (
            Control(f"{V}.denoise.luma_spatial", "Luma", "float", 0, 16, 0.5),
            Control(f"{V}.denoise.chroma_spatial", "Chroma", "float", 0, 16, 0.5),
            Control(f"{V}.denoise.luma_temporal", "Luma over time", "float", 0, 16, 0.5),
            Control(f"{V}.denoise.chroma_temporal", "Chroma over time", "float", 0, 16, 0.5),
        ),
    ),
    (
        "Levels and colour",
        "levels",
        V,
        (
            Control(
                f"{V}.levels.black", "Black level", "float", 0, 100, 1, tip="Source level that becomes black (16)."
            ),
            Control(f"{V}.levels.white", "White level", "float", 150, 255, 1, tip="Source level that becomes white."),
            Control(f"{V}.levels.brightness", "Brightness", "float", -0.5, 0.5, 0.01),
            Control(f"{V}.levels.contrast", "Contrast", "float", 0.25, 4, 0.01),
            Control(f"{V}.levels.gamma", "Gamma", "float", 0.25, 4, 0.01),
            Control(f"{V}.levels.saturation", "Saturation", "float", 0, 4, 0.01),
            Control(f"{V}.levels.temperature", "Cool to warm", "float", -1, 1, 0.05),
            Control(f"{V}.levels.tint", "Green to magenta", "float", -1, 1, 0.05),
        ),
    ),
    (
        "Sharpen",
        "sharpen",
        V,
        (
            Control(f"{V}.sharpen.amount", "Amount", "float", 0, 1.5, 0.05),
            Control(f"{V}.sharpen.radius", "Radius", "choice", choices=(("3", 3), ("5", 5), ("7", 7))),
        ),
    ),
)
SOUND_GROUPS = (
    (
        "Timing",
        "timing",
        A,
        (
            Control(
                f"{A}.timing.offset_ms",
                "Audio offset",
                "float",
                -5000,
                5000,
                1,
                " ms",
                tip="Measured audio cue minus video cue. Positive means the sound is late.",
            ),
            Control(
                f"{A}.timing.drift_ms_per_hour",
                "Audio drift",
                "float",
                -5000,
                5000,
                1,
                " ms/h",
                tip="Positive means the sound falls further behind as the tape plays.",
            ),
        ),
    ),
    (
        "Channels",
        "channels",
        A,
        (
            Control(f"{A}.channels.mode", "Channels", "choice", choices=_choices(CHANNEL_MODES)),
            Control(f"{A}.channels.left_gain_db", "Left gain", "float", -24, 24, 0.5, " dB"),
            Control(f"{A}.channels.right_gain_db", "Right gain", "float", -24, 24, 0.5, " dB"),
        ),
    ),
    (
        "Hum and rumble",
        "hum",
        A,
        (
            Control(f"{A}.hum.enabled", "Remove mains hum", "bool"),
            Control(f"{A}.hum.frequency", "Mains", "choice", choices=(("50 Hz", 50), ("60 Hz", 60))),
            Control(f"{A}.hum.harmonics", "Harmonics", "int", 1, 10, 1),
            Control(f"{A}.hum.highpass_hz", "Rumble filter", "float", 0, 200, 5, " Hz"),
        ),
    ),
    ("Hiss", "noise", A, (Control(f"{A}.noise.reduction_db", "Noise reduction", "float", 0, 40, 1, " dB"),)),
    (
        "Loudness",
        "loudness",
        A,
        (
            Control(f"{A}.loudness.enabled", "Normalise loudness", "bool"),
            Control(f"{A}.loudness.target_lufs", "Target", "float", -40, -8, 0.5, " LUFS"),
        ),
    ),
    (
        "Peak limiter",
        "limiter",
        A,
        (
            Control(f"{A}.limiter.enabled", "Limit peaks", "bool"),
            Control(f"{A}.limiter.ceiling_db", "Ceiling", "float", -12, 0, 0.1, " dB"),
        ),
    ),
)


def get_path(settings, path: str):
    for name in path.split("."):
        settings = getattr(settings, name)
    return settings


def set_path(settings, path: str, value):
    name, _, rest = path.partition(".")
    return replace(settings, **{name: set_path(getattr(settings, name), rest, value) if rest else value})


def session_name(source: Path) -> str:
    """The tape's name from tape.json, else the session folder's name."""
    try:
        name = json.loads((source.parent / "tape.json").read_text(encoding="utf-8")).get("tape")
    except (OSError, ValueError, AttributeError):
        name = None
    return name if isinstance(name, str) and name.strip() else source.parent.name


def recording_field_order(session: Path) -> tuple[str, str]:
    """(order, explanation) from this recording's own calibration evidence; never another tape's."""
    try:
        from capture.calibration.session import field_order_for

        decision = field_order_for(session)
        if decision.order in ("tff", "bff"):
            return decision.order, str(getattr(decision, "explanation", "") or "")
    except Exception:  # noqa: BLE001 - calibration evidence is optional; its absence must not break conversion
        log.debug("No calibration field order for %s", session, exc_info=True)
    try:
        counts = json.loads((session / "report.json").read_text())["master"]["field_order"]["idet_counts"]
        top, bottom = int(counts.get("tff", 0)), int(counts.get("bff", 0))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "unknown", ""
    if top + bottom >= 25 and (bottom >= 4 * top or top >= 4 * bottom):
        return (
            "bff" if bottom > top else "tff"
        ), "Measured automatically after capture; not yet confirmed by calibration."
    return "unknown", ""


def recording_sync(session: Path) -> tuple[float, float] | None:
    """(offset in ms, drift in ms per hour) recommended by calibration, or None."""
    try:
        from capture.calibration.session import correction_for

        correction = correction_for(session)
        if correction is None or correction.is_identity:
            return None
        return float(correction.offset_ms), float(correction.rate_ppm) * 3.6
    except Exception:  # noqa: BLE001 - optional evidence, and it needs NumPy
        log.debug("No calibration sync correction for %s", session, exc_info=True)
        return None


class Picture(QLabel):
    """A picture that rescales with its box instead of forcing the box to grow."""

    def __init__(self, text: str):
        super().__init__(text)
        self.picture: QPixmap | None = None
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumSize(200, 150)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.setStyleSheet("background: #000; color: #777; border-radius: 8px;")

    def show_picture(self, picture: QPixmap | None) -> None:
        self.picture = picture
        if picture is None:
            self.clear()
            self.setText("No picture")
        self.rescale()

    def rescale(self) -> None:
        if self.picture:
            self.setPixmap(
                self.picture.scaled(
                    self.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                )
            )

    def resizeEvent(self, event):  # noqa: N802 - Qt name
        self.rescale()
        super().resizeEvent(event)


class ConvertTab(QWidget):
    queue_changed = Signal()
    background_done = Signal(str, int, object)  # task, its number, result (or the exception it raised)

    def __init__(self, settings_store, library_root, *, state_dir: Path | None = None, runner=None):
        super().__init__()
        self.store = settings_store
        self.library_root = library_root
        self.state_dir = Path(state_dir) if state_dir else diagnostics_dir()
        self.runner: RunnerSettings = runner or RunnerSettings.detect(check_qtgmc=False)
        self.jobs_queue = ConversionQueue(self.state_dir / "conversion-queue.json")
        self.presets = PresetStore(self.state_dir / "restoration-presets")
        self.worker = QueueWorker(self.jobs_queue, self.runner, on_change=lambda job: self.queue_changed.emit())
        self.queue_changed.connect(self.refresh_queue)
        # FFmpeg calls for the preview, audio audition and level check run off the window's thread,
        # so the window never freezes on a slow disk or a heavy restoration recipe.
        self.background_tasks: dict[str, int] = {}
        self._task_numbers: dict[str, int] = {}
        self._task_handlers: dict[str, object] = {}
        self._preview_again = False
        self.background_done.connect(self._background_finished)
        self.source: Path | None = None
        self.source_name = ""
        self.probe: SourceProbe | None = None
        self.detected_order = "unknown"
        self.loading = False
        self.widgets: dict[str, QWidget] = {}
        self.sound = None
        self.recipe = self._saved_recipe()

        # -- source
        self.source_label = QLabel("No master chosen.")
        self.source_label.setWordWrap(True)
        pick = QPushButton("Choose master…")
        pick.clicked.connect(self.pick_source)
        self.field = QComboBox()
        for title, value in FIELD_CHOICES:
            self.field.addItem(title, value)
        self.aspect = QComboBox()
        self.aspect.addItems(["4:3", "16:9"])
        self.field.currentIndexChanged.connect(self.changed)
        self.aspect.currentIndexChanged.connect(self.changed)
        source_box = QGroupBox("Source")
        source_layout = QVBoxLayout(source_box)
        top = QHBoxLayout()
        top.addWidget(self.source_label, 1)
        top.addWidget(pick)
        source_layout.addLayout(top)
        shape = QHBoxLayout()
        shape.addWidget(QLabel("Field order"))
        shape.addWidget(self.field)
        shape.addWidget(QLabel("Shape"))
        shape.addWidget(self.aspect)
        shape.addStretch()
        source_layout.addLayout(shape)

        # -- preview
        self.preview_mode = QComboBox()
        self.preview_mode.addItems(PREVIEW_MODES)
        self.preview_mode.currentIndexChanged.connect(lambda: self.preview_timer.start())
        self.position = QSlider(Qt.Orientation.Horizontal)
        self.position.setRange(0, 1000)
        self.position.setValue(500)
        self.before = Picture("Before")
        self.after = Picture("After")
        self.preview_timer = QTimer(self, singleShot=True, interval=400)
        self.preview_timer.timeout.connect(self.render_preview)
        self.position.valueChanged.connect(lambda: self.preview_timer.start())
        self.play_original = QPushButton("Play original")
        self.play_processed = QPushButton("Play processed")
        self.play_original.clicked.connect(lambda: self.play_audio(False))
        self.play_processed.clicked.connect(lambda: self.play_audio(True))
        check_levels = QPushButton("Check for clipping")
        check_levels.clicked.connect(self.check_clipping)
        self.audio_note = QLabel()
        self.audio_note.setWordWrap(True)
        preview_box = QGroupBox("Preview")
        preview_layout = QVBoxLayout(preview_box)
        pictures = QHBoxLayout()
        pictures.addWidget(self.before)
        pictures.addWidget(self.after)
        preview_layout.addLayout(pictures, 1)
        bar = QHBoxLayout()
        bar.addWidget(self.preview_mode)
        bar.addWidget(self.position, 1)
        preview_layout.addLayout(bar)
        sound_bar = QHBoxLayout()
        for button in (self.play_original, self.play_processed, check_levels):
            sound_bar.addWidget(button)
        sound_bar.addWidget(self.audio_note, 1)
        preview_layout.addLayout(sound_bar)

        # -- queue
        self.queue = QListWidget()
        self.progress = QProgressBar()
        self.progress.setFormat("%p%")
        self.queue_status = QLabel("Queue empty.")
        self.queue_status.setWordWrap(True)
        self.start = QPushButton("Start queue")
        self.start.setObjectName("primary")
        self.start.clicked.connect(self.toggle_queue)
        queue_box = QGroupBox("Queue")
        queue_layout = QVBoxLayout(queue_box)
        queue_layout.addWidget(self.queue)
        queue_layout.addWidget(self.queue_status)
        queue_layout.addWidget(self.progress)
        buttons = QHBoxLayout()
        buttons.addWidget(self.start)
        for title, action in (
            ("Cancel", self.cancel_selected),
            ("Retry", self.retry_selected),
            ("Remove", self.remove_selected),
            ("Up", lambda: self.move_selected(-1)),
            ("Down", lambda: self.move_selected(1)),
            ("Clear finished", self.clear_finished),
        ):
            button = QPushButton(title)
            button.clicked.connect(action)
            buttons.addWidget(button)
        buttons.addStretch()
        queue_layout.addLayout(buttons)

        # -- settings
        self.profile = QComboBox()
        for profile in PROFILES.values():
            self.profile.addItem(profile.title, profile.id)
        self.profile.currentIndexChanged.connect(self.apply_profile)
        self.profile_note = QLabel()
        self.profile_note.setWordWrap(True)
        output_page = QWidget()
        output_form = QFormLayout(output_page)
        output_form.addRow("Profile", self.profile)
        output_form.addRow(self.profile_note)
        for control in OUTPUT_CONTROLS:
            self._add_row(output_form, control)

        self.preset = QComboBox()
        self.preset.activated.connect(self.apply_preset)
        save_preset = QPushButton("Save as…")
        save_preset.clicked.connect(self.save_preset)
        delete_preset = QPushButton("Delete")
        delete_preset.clicked.connect(self.delete_preset)
        preset_row = QHBoxLayout()
        preset_row.addWidget(QLabel("Restoration preset"))
        preset_row.addWidget(self.preset, 1)
        preset_row.addWidget(save_preset)
        preset_row.addWidget(delete_preset)
        self.picture_page = self._groups_page(PICTURE_GROUPS, preset_row)
        self.sound_page = self._groups_page(SOUND_GROUPS, None)

        pages = QTabWidget()
        for title, page in (("Output", output_page), ("Picture", self.picture_page), ("Sound", self.sound_page)):
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(page)
            pages.addTab(scroll, title)
        self.warning = QLabel()
        self.warning.setStyleSheet("color: #ef5350")
        self.warning.setWordWrap(True)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.auto = QCheckBox("Convert automatically after each good recording")
        self.auto.setChecked(self.store.value("auto_convert", "false") == "true")
        self.auto.toggled.connect(lambda on: self.store.setValue("auto_convert", "true" if on else "false"))
        add = QPushButton("Add to queue")
        add.setObjectName("primary")
        add.setMinimumHeight(40)
        add.clicked.connect(self.add_current)
        side = QWidget()
        side_layout = QVBoxLayout(side)
        side_layout.addWidget(pages, 1)
        side_layout.addWidget(self.warning)
        side_layout.addWidget(self.note)
        side_layout.addWidget(self.auto)
        side_layout.addWidget(add)
        side.setFixedWidth(480)

        left = QVBoxLayout()
        left.addWidget(source_box)
        left.addWidget(preview_box, 1)
        left.addWidget(queue_box, 1)
        layout = QHBoxLayout(self)
        layout.addLayout(left, 1)
        layout.addWidget(side)

        self.reload_presets()
        self.show_recipe(self.recipe)
        self.refresh_queue()
        for warning in self.jobs_queue.warnings:
            log.warning("%s", warning)

    # ------------------------------------------------------------ building rows
    def _add_row(self, form: QFormLayout, control: Control) -> None:
        widget: QWidget
        if control.kind == "bool":
            widget = QCheckBox(control.label)
            widget.toggled.connect(self.changed)
            form.addRow(widget)
        else:
            if control.kind == "choice":
                widget = QComboBox()
                for title, value in control.choices:
                    widget.addItem(str(title), value)
                widget.currentIndexChanged.connect(self.changed)
            elif control.kind == "int":
                widget = QSpinBox(minimum=int(control.low), maximum=int(control.high), singleStep=int(control.step))
                widget.setSuffix(control.suffix)
                widget.valueChanged.connect(self.changed)
            else:
                widget = QDoubleSpinBox(minimum=control.low, maximum=control.high, singleStep=control.step)
                widget.setDecimals(2)
                widget.setSuffix(control.suffix)
                widget.valueChanged.connect(self.changed)
            form.addRow(control.label, widget)
        if control.tip:
            widget.setToolTip(control.tip)
        widget.setAccessibleName(control.label)
        self.widgets[control.path] = widget

    def _groups_page(self, groups, header) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        if header is not None:
            layout.addLayout(header)
        for title, name, owner, controls in groups:
            box = QGroupBox(title)
            form = QFormLayout(box)
            for control in controls:
                self._add_row(form, control)
            reset = QPushButton("Reset")
            reset.setAccessibleName(f"Reset {title}")
            reset.clicked.connect(lambda _=False, owner=owner, name=name: self.reset_group(owner, name))
            form.addRow(reset)
            layout.addWidget(box)
        layout.addStretch()
        return page

    # ------------------------------------------------------------ recipe <-> widgets
    def _saved_recipe(self) -> Recipe:
        text = self.store.value("convert_recipe", "")
        if text:
            try:
                recipe = Recipe.from_json(str(text))
                # The field order belongs to each recording; it is never remembered between tapes.
                return recipe.with_source(field_order="unknown", field_order_evidence="")
            except RecipeError as error:
                log.warning("Saved conversion settings were not usable (%s); using the default profile.", error)
        return recipe_for(DEFAULT_PROFILE)

    def _set_widget(self, path: str, value) -> None:
        widget = self.widgets[path]
        if isinstance(widget, QCheckBox):
            widget.setChecked(bool(value))
        elif isinstance(widget, QComboBox):
            index = widget.findData(value)
            if index < 0 and value not in (None, ""):
                widget.addItem(str(value), value)
                index = widget.count() - 1
            widget.setCurrentIndex(index)
        else:
            widget.setValue(value)

    def _widget_value(self, path: str):
        widget = self.widgets[path]
        if isinstance(widget, QCheckBox):
            return widget.isChecked()
        if isinstance(widget, QComboBox):
            return widget.currentData()
        return widget.value()

    def _fill_speeds(self, codec: str, wanted: str) -> None:
        speeds = self.widgets["video.speed"]
        speeds.clear()
        for speed in VIDEO_ENCODERS.get(codec, {}).get("speeds", []):
            speeds.addItem(speed, speed)
        if speeds.count():
            index = speeds.findData(wanted)
            speeds.setCurrentIndex(index if index >= 0 else speeds.findData(VIDEO_ENCODERS[codec]["speed_default"]))

    def show_recipe(self, recipe: Recipe) -> None:
        self.loading = True
        self._fill_speeds(recipe.video.codec, recipe.video.speed)
        for path in self.widgets:
            if path != "video.speed":
                self._set_widget(path, get_path(recipe, path))
        self.aspect.setCurrentText(recipe.source.display_aspect)
        self.profile.setCurrentIndex(self.profile.findData(matching_profile(recipe)))
        self.loading = False
        self.changed()

    def current_recipe(self) -> Recipe:
        recipe = self.recipe
        for path in self.widgets:
            value = self._widget_value(path)
            if path == "video.speed":
                value = value or ""
            recipe = set_path(recipe, path, value)
        choice = self.field.currentData()
        order = self.detected_order if choice == "auto" else choice
        evidence = "this recording's calibration" if choice == "auto" else "chosen by hand"
        recipe = recipe.with_source(
            field_order=order,
            field_order_evidence=evidence if order != "unknown" else "",
            display_aspect=self.aspect.currentText(),
        )
        return replace(recipe, profile=matching_profile(recipe))

    def changed(self, *_) -> None:
        if self.loading:
            return
        codec = self._widget_value("video.codec")
        if codec != self.recipe.video.codec:
            # A different encoder has its own quality scale and speed names.
            self.loading = True
            encoder = VIDEO_ENCODERS[codec]
            self._fill_speeds(codec, encoder.get("speed_default", ""))
            if "default" in encoder:
                self.widgets["video.quality"].setValue(encoder["default"])
            self.loading = False
        self.recipe = self.current_recipe()
        recipe = self.recipe
        lossless = VIDEO_ENCODERS[recipe.video.codec]["lossless"]
        self.widgets["video.quality"].setEnabled(not lossless)
        self.widgets["video.speed"].setEnabled(not lossless)
        self.widgets["audio.bitrate_kbps"].setEnabled("bitrates" in AUDIO_ENCODERS[recipe.audio.codec])
        self.widgets["deinterlace.qtgmc_preset"].setEnabled(recipe.deinterlace.method == "qtgmc")
        processing = not recipe.passthrough()
        self.picture_page.setEnabled(processing)
        self.sound_page.setEnabled(processing)
        if recipe.deinterlace.method == "qtgmc" and not self.runner.qtgmc_checked:
            self.runner.check_qtgmc()

        self.loading = True
        self.profile.setCurrentIndex(self.profile.findData(recipe.profile))
        self.loading = False
        self.profile_note.setText(PROFILES[recipe.profile].description)
        self.store.setValue("convert_recipe", recipe.to_json())
        self.warning.setText(" ".join(self.problems(recipe)))
        notes = self.runner.capabilities.adapt(recipe)[1] + list(recipe.warnings())
        if recipe.deinterlace.method == "qtgmc" and not self.runner.qtgmc_available:
            notes.append(f"{self.runner.qtgmc_detail} {recipe.deinterlace.fallback.upper()} will be used instead.")
        self.note.setText(" ".join(notes))
        self.preview_timer.start()

    def problems(self, recipe: Recipe) -> list[str]:
        """What stops these settings from running here, after any encoder stand-in."""
        recipe, _ = self.runner.capabilities.adapt(recipe)
        return recipe.problems() + self.runner.capabilities.missing(recipe, self.runner.qtgmc_available)

    def apply_profile(self, *_) -> None:
        if self.loading:
            return
        profile = self.profile.currentData()
        if profile and profile != matching_profile(self.recipe):
            self.recipe = recipe_for(profile, self.recipe.source)
            self.show_recipe(self.recipe)

    def reset_group(self, owner: str, name: str) -> None:
        module = video_settings if owner == V else audio_settings
        self.recipe = replace(self.recipe, **{owner: module.reset_filter(getattr(self.recipe, owner), name)})
        self.show_recipe(self.recipe)

    # ------------------------------------------------------------ restoration presets
    def reload_presets(self) -> None:
        self.preset.clear()
        self.preset.addItem("Choose…", None)
        for name, preset in sorted(self.presets.all().items(), key=lambda item: (not item[1].built_in, item[0])):
            self.preset.addItem(name, name)
            self.preset.setItemData(self.preset.count() - 1, preset.description, Qt.ItemDataRole.ToolTipRole)

    def apply_preset(self, *_) -> None:
        name = self.preset.currentData()
        if not name:
            return
        if self.recipe.passthrough():
            QMessageBox.information(self, "Preservation copy", "A preservation copy carries no restoration.")
            return
        preset = self.presets.get(name)
        # Timing belongs to the tape, so a preset never changes it.
        sound = replace(preset.audio, timing=self.recipe.audio_restoration.timing)
        self.recipe = replace(self.recipe, video_restoration=preset.video, audio_restoration=sound)
        self.show_recipe(self.recipe)

    def save_preset(self) -> None:
        name, accepted = QInputDialog.getText(self, "Save restoration preset", "Preset name")
        if not accepted or not name.strip():
            return
        try:
            sound = replace(self.recipe.audio_restoration, timing=AudioRestoration().timing)
            self.presets.save(name, self.recipe.video_restoration, sound)
        except (ValueError, OSError) as error:
            QMessageBox.warning(self, "Preset not saved", str(error))
            return
        self.reload_presets()
        self.preset.setCurrentIndex(self.preset.findData(name.strip()))

    def delete_preset(self) -> None:
        name = self.preset.currentData()
        if not name:
            return
        try:
            self.presets.delete(name)
        except (ValueError, KeyError, OSError) as error:
            QMessageBox.information(self, "Preset not deleted", str(error))
            return
        self.reload_presets()

    # ------------------------------------------------------------ source and previews
    def pick_source(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self, "Choose a master", str(self.library_root()), "Video (*.mkv *.mp4 *.avi *.mov)"
        )
        if chosen:
            self.set_source(Path(chosen))

    def set_source(self, path, name: str | None = None) -> None:
        self.source = Path(path)
        self.source_name = name or session_name(self.source)
        try:
            self.probe = probe_source(self.source, self.runner.tools)
        except ConversionError as error:
            self.probe = None
            self.source_label.setText(f"<b>{self.source_name}</b> · {error}")
            return
        session = self.source.parent
        self.detected_order, explanation = recording_field_order(session)
        self.field.setCurrentIndex(0)
        order_text = self.detected_order.upper() if self.detected_order != "unknown" else "not known yet"
        self.field.setItemText(0, f"From this recording ({order_text})")
        self.field.setToolTip(explanation)
        sync = recording_sync(session)
        sync_text = ""
        if sync and not self.recipe.passthrough():
            timing = replace(self.recipe.audio_restoration.timing, offset_ms=sync[0], drift_ms_per_hour=sync[1])
            self.recipe = set_path(self.recipe, f"{A}.timing", timing)
            sync_text = " · sync correction from calibration"
        elif not sync:
            self.recipe = set_path(self.recipe, f"{A}.timing", AudioRestoration().timing)
        self.source_label.setText(
            f"<b>{self.source_name}</b> · {self.probe.duration / 60:.0f} min · "
            f"{session.name}/{self.source.name}{sync_text}"
        )
        self.source_label.setToolTip(str(self.source))
        self.show_recipe(self.recipe)

    def _in_background(self, task: str, work, done) -> None:
        """Run ``work()`` on another thread and hand its result to ``done`` on the window's thread.

        Only the newest call per ``task`` is delivered; an exception is delivered as the result.
        """
        number = self._task_numbers[task] = self._task_numbers.get(task, 0) + 1
        self._task_handlers[task] = done
        self.background_tasks[task] = number

        def run():
            try:
                result = work()
            except Exception as error:  # noqa: BLE001 - delivered to the handler, which reports it
                result = error
            try:
                self.background_done.emit(task, number, result)
            except RuntimeError:
                pass  # The window was closed while FFmpeg ran.

        threading.Thread(target=run, daemon=True, name=f"convert-{task}").start()

    def _background_finished(self, task: str, number: int, result) -> None:
        if self._task_numbers.get(task) != number:
            return  # A newer request replaced this one.
        self.background_tasks.pop(task, None)
        handler = self._task_handlers.pop(task, None)
        if handler is not None:
            handler(result)

    def _frame_data(self, recipe: Recipe, source: Path, probe, position: float, mode: str):
        """One preview picture as (bytes, width, height), or None. Safe on any thread."""
        try:
            command, width, height = preview.picture_command(
                recipe, source, probe, position, mode=mode, tools=self.runner.tools
            )
            data = subprocess.run(command, capture_output=True, timeout=30, check=True).stdout
        except (subprocess.SubprocessError, OSError, ValueError):
            return None
        frame = preview.last_frame(data, width, height)
        return None if frame is None else (frame, width, height)

    @staticmethod
    def _pixmap(frame) -> QPixmap | None:
        if frame is None:
            return None
        data, width, height = frame
        return QPixmap.fromImage(QImage(data, width, height, width * 3, QImage.Format.Format_RGB888).copy())

    def render_preview(self) -> None:
        if not self.source or not self.probe:
            return
        if "preview" in self.background_tasks:
            self._preview_again = True  # One FFmpeg at a time; the newest settings are drawn next.
            return
        recipe, source, probe = self.recipe, self.source, self.probe
        usable = not recipe.problems()
        split = PREVIEW_MODES[self.preview_mode.currentText()] == "split"
        position = probe.duration * self.position.value() / 1000
        self.before.setVisible(not split)

        def work():
            if split:
                return {"after": self._frame_data(recipe, source, probe, position, "split") if usable else None}
            return {
                "before": self._frame_data(recipe, source, probe, position, "before"),
                "after": self._frame_data(recipe, source, probe, position, "after") if usable else None,
            }

        def done(frames):
            if self._preview_again:
                self._preview_again = False
                self.render_preview()  # The settings moved on while this one was drawn.
                return
            if isinstance(frames, Exception) or source != self.source:
                return
            if "before" in frames:
                self.before.show_picture(self._pixmap(frames["before"]))
            self.after.show_picture(self._pixmap(frames["after"]))

        self._in_background("preview", work, done)

    def play_audio(self, processed: bool) -> None:
        if not self.source or not self.probe:
            return
        try:
            from PySide6.QtMultimedia import QSoundEffect
        except ImportError:
            self.audio_note.setText("Audio playback needs the Qt Multimedia package.")
            return
        position = self.probe.duration * self.position.value() / 1000
        command = preview.audio_command(
            self.recipe, self.source, position, 10.0, processed=processed, tools=self.runner.tools
        )
        self.audio_note.setText("Preparing 10 seconds of audio…")

        def work():
            return subprocess.run(command, capture_output=True, timeout=60, check=True).stdout

        def done(data):
            if isinstance(data, Exception):
                self.audio_note.setText("That section of audio could not be read.")
                return
            name = f"capture-audio-preview-{'processed' if processed else 'original'}.wav"
            clip = Path(tempfile.gettempdir()) / name
            try:
                clip.write_bytes(data)
            except OSError:
                self.audio_note.setText("The audio clip could not be saved to play it.")
                return
            self.sound = QSoundEffect(self)
            self.sound.setSource(QUrl.fromLocalFile(str(clip)))
            self.sound.play()
            self.audio_note.setText("Playing 10 seconds, " + ("processed." if processed else "original."))

        self._in_background("audio", work, done)

    def check_clipping(self) -> None:
        if not self.source or not self.probe:
            return
        source, ffmpeg = self.source, self.runner.tools.ffmpeg
        position = max(0.0, self.probe.duration * self.position.value() / 1000 - 30)
        self.audio_note.setText("Measuring one minute of audio…")

        def done(levels):
            if isinstance(levels, Exception):
                expected = isinstance(levels, (RuntimeError, subprocess.SubprocessError, OSError))
                self.audio_note.setText(str(levels) if expected else "The audio levels could not be measured.")
                return
            self.audio_note.setText(clipping_report(levels) + " (one minute around the preview position)")

        self._in_background(
            "levels", lambda: measure_levels(source, ffmpeg, start=position, duration=60.0, timeout=120), done
        )

    # ------------------------------------------------------------ queue
    @property
    def jobs(self) -> list[Job]:
        return self.jobs_queue.jobs

    def add_current(self):
        if not self.source:
            QMessageBox.information(self, "No master", "Choose a master first.")
            return None
        return self.add(self.source, self.source_name, self.recipe)

    def add(self, source, name: str, recipe: Recipe, start: bool = False, **section):
        issues = self.problems(recipe)
        if issues:
            QMessageBox.warning(self, "Check settings", " ".join(issues))
            return None
        # Queue what will really run, so the queue, the record and the history all name the true encoder.
        recipe, _ = self.runner.capabilities.adapt(recipe)
        source = Path(source)
        try:
            probe = self.probe if self.source == source and self.probe else probe_source(source, self.runner.tools)
            job = self.jobs_queue.add(
                source, recipe, name=name, duration=probe.duration, source_bytes=source.stat().st_size, **section
            )
        except (ConversionError, QueueError, OSError) as error:
            QMessageBox.warning(self, "Not added", str(error))
            return None
        self.refresh_queue()
        if start and not self.running():
            self.toggle_queue()
        return job

    def queue_recording(self, path, start: bool = True) -> tuple[Job | None, str]:
        """Queue a copy of the recording in ``path`` with the current settings and its own field order.

        Never shows a dialog.  Returns the new job, or ``None`` with the reason in plain words
        (for example that the recording's field order is not known yet).
        """
        master = Path(path) / "master.mkv"
        order, _ = recording_field_order(Path(path))
        recipe = self.recipe.with_source(
            field_order=order, field_order_evidence="this recording's calibration" if order != "unknown" else ""
        )
        issues = self.problems(recipe)
        if issues:
            return None, " ".join(issues)
        recipe, _ = self.runner.capabilities.adapt(recipe)
        try:
            probe = probe_source(master, self.runner.tools)
            job = self.jobs_queue.add(
                master, recipe, name=session_name(master), duration=probe.duration, source_bytes=master.stat().st_size
            )
        except (ConversionError, QueueError, OSError) as error:
            return None, str(error)
        self.refresh_queue()
        if start and not self.running():
            self.toggle_queue()
        return job, ""

    def recorded(self, path, passed) -> None:
        """Called after each recording: queue a copy when the recording verified and auto-convert is on."""
        if not (passed and self.auto.isChecked()):
            return
        job, reason = self.queue_recording(path)
        if job is None:
            # Never interrupt a capture session with a dialog; say why in the log and the status line.
            log.warning("Automatic conversion of %s skipped: %s", Path(path) / "master.mkv", reason)
            self.queue_status.setText("Automatic conversion skipped: " + reason)

    def selected(self) -> Job | None:
        row = self.queue.currentRow()
        return self.jobs[row] if 0 <= row < len(self.jobs) else None

    def _act(self, action) -> None:
        job = self.selected()
        if job is None:
            return
        try:
            action(job)
        except QueueError as error:
            QMessageBox.information(self, "Queue", str(error))
        self.refresh_queue()

    def cancel_selected(self) -> None:
        self._act(lambda job: self.worker.cancel(job.id))

    def retry_selected(self) -> None:
        self._act(lambda job: (self.jobs_queue.retry(job.id), self.worker.wake()))

    def remove_selected(self) -> None:
        self._act(lambda job: self.jobs_queue.remove(job.id))

    def move_selected(self, offset: int) -> None:
        row = self.queue.currentRow()
        self._act(lambda job: self.jobs_queue.move_by(job.id, offset))
        self.queue.setCurrentRow(max(0, min(row + offset, self.queue.count() - 1)))

    def clear_finished(self) -> None:
        self.jobs_queue.clear_finished()
        self.refresh_queue()

    def running(self) -> bool:
        return self.worker.started and not self.jobs_queue.paused

    def toggle_queue(self) -> None:
        if self.running():
            self.worker.pause()
        else:
            self.worker.resume()
            self.worker.start()
        self.refresh_queue()

    def pause_for_recording(self) -> None:
        """Freeze background conversion at once; recording always comes first."""
        if self.running():
            self.worker.pause()
            self.refresh_queue()

    def resume_after_recording(self) -> None:
        """Carry on with conversions that were frozen to protect a recording."""
        if self.worker.started and self.jobs_queue.paused:
            self.worker.resume()
            self.refresh_queue()

    @staticmethod
    def _duration(seconds: float) -> str:
        seconds = int(seconds)
        return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"

    def describe(self, job: Job) -> str:
        detail = STATE_TEXT.get(job.state, job.state)
        if job.state == RUNNING:
            detail = f"{job.progress:.0%}"
            if job.speed > 0:
                detail += f" · {job.speed:.1f}x speed"
            remaining = job.remaining_seconds()
            if remaining is not None:
                detail += f" · {self._duration(remaining)} left"
            if self.jobs_queue.paused:
                detail += " · paused"
        elif job.state == FAILED:
            detail = f"Failed: {job.error}"
        size = job.output_bytes if job.state == DONE else job.estimated_bytes
        size_text = f" · {'' if job.state == DONE else 'about '}{size / 1e9:.2f} GB" if size else ""
        profile = PROFILES.get(job.recipe.get("profile", ""), PROFILES["custom"]).title
        if job.recipe.get("video", {}).get("codec") == "libopenh264":
            profile += ", OpenH264"
        return f"{job.name}  →  {Path(job.output).name}   [{profile}]   {detail}{size_text}"

    def refresh_queue(self) -> None:
        row = self.queue.currentRow()
        jobs = list(self.jobs)
        while self.queue.count() > len(jobs):
            self.queue.takeItem(self.queue.count() - 1)
        for index, job in enumerate(jobs):
            text = self.describe(job)
            if index < self.queue.count():
                self.queue.item(index).setText(text)
            else:
                self.queue.addItem(text)
            self.queue.item(index).setToolTip(job.error or "\n".join(job.notes))
        if 0 <= row < self.queue.count():
            self.queue.setCurrentRow(row)
        counts = self.jobs_queue.counts()
        current = self.worker.current
        self.progress.setValue(int(current.progress * 100) if current else 0)
        if not jobs:
            status = "Queue empty."
        elif counts[WAITING] or counts[RUNNING]:
            status = f"{counts[WAITING]} waiting."
            if counts[RUNNING]:
                status = f"Converting. {status}"
            remaining = self.jobs_queue.remaining_seconds()
            if remaining and self.running():
                status += f" About {self._duration(remaining)} left in all."
            if not self.running():
                status += " Paused." if self.worker.started else " Press Start queue."
        elif counts[FAILED]:
            status = f"{counts[FAILED]} failed. Select one to see why, or Retry."
        else:
            status = "All done."
        self.queue_status.setText(status)
        self.start.setText("Pause" if self.running() else "Start queue")

    def busy(self) -> bool:
        return self.worker.busy() and not self.jobs_queue.paused

    def shutdown(self) -> None:
        """Stop converting.  A job in progress goes back to waiting and restarts next time."""
        self.worker.stop()
