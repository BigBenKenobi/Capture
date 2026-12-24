"""Turn a recipe and a master into the exact FFmpeg command line(s) to run.

:func:`build_plan` is a pure function: given the same job, source facts and
tool availability it returns the same commands, which is what makes a stored
recipe reproducible.  It also returns what the finished file is expected to
look like, for :mod:`capture.conversion.validate`.

The master is only ever named as an input.  The output path is always a new
file and FFmpeg is told (``-n``) never to overwrite.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from capture.conversion.capabilities import Tools
from capture.conversion.colour import ColourTags, Geometry, output_geometry
from capture.conversion.recipe import AUDIO_ENCODERS, CONTAINERS, VIDEO_ENCODERS, Recipe
from capture.restoration.audio import SAMPLE_RATE, audio_chain
from capture.restoration.deinterlace import qtgmc_pipe_command, qtgmc_script
from capture.restoration.video import Step, chain_text, video_chain


class ConversionError(RuntimeError):
    """A conversion cannot be planned or did not complete."""


@dataclass(frozen=True)
class Chapter:
    """A chapter marker.  ``time`` is in seconds on the master's own timeline."""

    time: float
    title: str = ""


@dataclass(frozen=True)
class JobSpec:
    source: Path
    output: Path
    recipe: Recipe
    # Optional section of the master, in seconds from its start.
    start: float | None = None
    end: float | None = None
    chapters: tuple[Chapter, ...] = ()
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SourceProbe:
    """The facts about a master that planning needs."""

    duration: float
    width: int
    height: int
    pix_fmt: str
    sar: Fraction | None
    frame_rate: Fraction
    video_codec: str
    field_order: str
    colour: dict
    has_audio: bool
    audio_codec: str = ""
    sample_rate: int = 0
    channels: int = 0
    video_start: float = 0.0
    audio_start: float = 0.0


def _fraction(text, default=None):
    try:
        value = Fraction(str(text).replace(":", "/"))
        return value if value > 0 else default
    except (ValueError, ZeroDivisionError):
        return default


def _float(text, default=0.0) -> float:
    try:
        return float(text)
    except (TypeError, ValueError):
        return default


def probe_json(path: Path | str, tools: Tools | None = None) -> dict:
    tools = tools or Tools.from_environment()
    try:
        output = subprocess.run(
            [tools.ffprobe, "-v", "error", "-show_format", "-show_streams", "-show_chapters", "-of", "json", str(path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return json.loads(output.stdout)
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or "").strip().splitlines()
        reason = detail[-1] if detail else "ffprobe failed"
        raise ConversionError(f"{Path(path).name} could not be read: {reason}") from error
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise ConversionError(f"{Path(path).name} could not be read: {error}") from error


def _recovered_duration(path: Path, tools: Tools | None) -> float:
    from ..recovery import recovered_copy  # Imported here: recovery is only needed for this rare case.

    copy = recovered_copy(path.parent) if path.name == "master.mkv" else None
    if copy is None:
        return 0.0
    try:
        data = probe_json(copy, tools)
    except ConversionError:
        return 0.0
    return _float(data.get("format", {}).get("duration"))  # Counted like the master's: the caller removes the start.


def probe_source(path: Path | str, tools: Tools | None = None) -> SourceProbe:
    data = probe_json(path, tools)
    streams = data.get("streams", [])
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    audio = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)
    if video is None:
        raise ConversionError(f"{Path(path).name} has no video.")
    container = data.get("format", {})
    duration = _float(container.get("duration")) or _float(video.get("duration"))
    if duration <= 0:
        # An interrupted master has no length written in it. Once it has been recovered, the
        # recovered copy (the same packets in a finished file) says how long it is.
        duration = _recovered_duration(Path(path), tools)
    if duration <= 0:
        raise ConversionError(
            f"{Path(path).name} is an interrupted recording that was never finished, so its length is not known. "
            'Use "Recover interrupted recordings" on the Record tab first.'
        )
    origin = _float(container.get("start_time"))
    if origin > 0 and "matroska" in container.get("format_name", ""):
        # Matroska's "duration" is the time of the last packet's end, counted from zero. A capture
        # device can deliver its first frame late, so the content is shorter by the start time.
        duration = max(0.0, duration - origin) or duration
    return SourceProbe(
        duration=duration,
        width=int(video.get("width", 0)),
        height=int(video.get("height", 0)),
        pix_fmt=video.get("pix_fmt", ""),
        sar=_fraction(video.get("sample_aspect_ratio")),
        frame_rate=_fraction(video.get("avg_frame_rate")) or _fraction(video.get("r_frame_rate"), Fraction(25)),
        video_codec=video.get("codec_name", ""),
        field_order=video.get("field_order", "unknown"),
        colour={key: video.get(key) for key in ("color_primaries", "color_transfer", "color_space", "color_range")},
        has_audio=audio is not None,
        audio_codec=(audio or {}).get("codec_name", ""),
        sample_rate=int(_float((audio or {}).get("sample_rate"))),
        channels=int((audio or {}).get("channels", 0)),
        video_start=_float(video.get("start_time")) - origin,
        audio_start=_float((audio or {}).get("start_time")) - origin,
    )


@dataclass(frozen=True)
class Expected:
    """What a correctly made output must look like."""

    container: str
    video_codec: str
    width: int
    height: int
    sar: Fraction
    pix_fmt: str
    frame_rate: Fraction
    interlaced: bool
    field_order: str | None
    colour: ColourTags | None
    audio_codec: str | None
    sample_rate: int
    channels: int
    duration: float
    # Decoded picture and sound must equal this section of the source exactly.
    identical_to_source: bool = False


@dataclass(frozen=True)
class Plan:
    commands: tuple[tuple[str, ...], ...]
    files: dict
    expected: Expected
    video_steps: tuple[Step, ...]
    audio_filters: tuple[str, ...]
    notes: tuple[str, ...]
    loudness_command: tuple[str, ...] | None

    @property
    def piped(self) -> bool:
        return len(self.commands) > 1

    def describe(self) -> dict:
        """The plan as plain data, for the conversion record."""
        return {
            "commands": [list(command) for command in self.commands],
            "video_filters": [{"stage": step.stage, "filter": step.filter} for step in self.video_steps],
            "audio_filters": list(self.audio_filters),
            "notes": list(self.notes),
        }


def _seconds(value: float) -> str:
    return f"{value:.6f}"


def _escape_metadata(text: str) -> str:
    for character in "\\=;#":
        text = text.replace(character, "\\" + character)
    return text.replace("\n", "\\\n")


def chapters_file(chapters, start: float, duration: float) -> str:
    """An FFmpeg metadata file placing the chapters on the output's timeline."""
    kept = sorted((chapter.time - start, chapter.title) for chapter in chapters if 0 <= chapter.time - start < duration)
    lines = [";FFMETADATA1"]
    for index, (time, title) in enumerate(kept):
        finish = kept[index + 1][0] if index + 1 < len(kept) else duration
        lines += [
            "[CHAPTER]",
            "TIMEBASE=1/1000",
            f"START={round(time * 1000)}",
            f"END={round(finish * 1000)}",
            f"title={_escape_metadata(title or f'Chapter {index + 1}')}",
        ]
    return "\n".join(lines) + "\n"


OPENH264_CEILING = "20M"


def _video_encoder_options(recipe: Recipe, interlaced: bool, field_order: str = "") -> list[str]:
    video = recipe.video
    encoder = VIDEO_ENCODERS[video.codec]
    if video.codec == "copy":
        return ["-c:v", "copy"]
    if video.codec == "ffv1":
        return ["-c:v", "ffv1", "-level", "3", "-g", "1", "-slicecrc", "1", "-slices", "16"]
    if video.codec == "libopenh264":
        # OpenH264 has no CRF.  Quality mode with the quantiser pinned gives constant quality;
        # the bitrate is only a ceiling it must be given and never reaches at these sizes.
        quantiser = str(video.quality)
        return [
            *("-c:v", "libopenh264", "-rc_mode", "quality", "-b:v", OPENH264_CEILING),
            *("-qmin", quantiser, "-qmax", quantiser, "-profile:v", "high", "-coder", "cabac"),
        ]
    options = ["-c:v", video.codec, encoder["quality"], str(video.quality), "-preset", video.speed]
    if video.codec == "hevc_nvenc":
        options += ["-rc", "vbr", "-b:v", "0"]
    if video.level:
        options += ["-level:v", video.level]
    if interlaced:
        # Interlaced coding (x264 only; checked by Recipe.problems).  x264 takes the field order
        # from its own option, not from the frames, so it is stated here.
        options += ["-flags", "+ildct+ilme", "-x264-params", f"{field_order}=1"]
    if encoder["result"] == "hevc" and recipe.container == "mp4":
        options += ["-tag:v", "hvc1"]  # Lets Apple devices and most televisions play H.265 in MP4.
    return options


def _audio_encoder_options(recipe: Recipe) -> list[str]:
    audio = recipe.audio
    if audio.codec == "copy":
        return ["-c:a", "copy"]
    options = ["-c:a", audio.codec]
    if "bitrates" in AUDIO_ENCODERS[audio.codec]:
        options += ["-b:a", f"{audio.bitrate_kbps}k"]
    if audio.codec == "flac":
        options += ["-compression_level", "8"]
    return options + ["-ar", str(SAMPLE_RATE), "-ac", "2"]


def build_plan(
    spec: JobSpec,
    probe: SourceProbe,
    *,
    tools: Tools | None = None,
    qtgmc_available: bool = False,
    work_dir: Path | None = None,
    output: Path | None = None,
    threads: int | None = None,
) -> Plan:
    """Plan one conversion.

    ``output`` is where FFmpeg writes (the runner passes a temporary name and
    publishes it only after validation); it defaults to ``spec.output``.
    ``work_dir`` holds small support files (chapter list, QTGMC script).
    """
    tools = tools or Tools.from_environment()
    recipe = spec.recipe
    issues = recipe.problems()
    if issues:
        raise ConversionError("These settings cannot be used: " + " ".join(issues))
    source, target = Path(spec.source), Path(output or spec.output)
    work_dir = Path(work_dir) if work_dir else target.parent
    start = float(spec.start or 0.0)
    end = float(spec.end) if spec.end is not None else None
    if start < 0 or start >= probe.duration or (end is not None and end <= start):
        raise ConversionError("The chosen section is outside the recording.")
    if end is not None and end >= probe.duration:
        end = None
    duration = (end if end is not None else probe.duration) - start
    trimmed = start > 0 or end is not None
    notes: list[str] = []
    files: dict = {}

    head = [
        tools.ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-nostats",
        "-loglevel",
        "level+warning",
        "-progress",
        "pipe:1",
        "-n",
    ]
    if threads:
        head += ["-threads", str(threads)]

    def window(begin: float, length: float | None) -> list[str]:
        options = ["-ss", _seconds(begin)] if begin > 0 else []
        return options + (["-t", _seconds(length)] if length is not None else [])

    container = CONTAINERS[recipe.container]
    tail = []
    for key in sorted(spec.metadata):
        tail += ["-metadata", f"{key}={spec.metadata[key]}"]
    if recipe.container == "mp4":
        tail += ["-movflags", "+faststart"]
    tail += ["-f", container["format"], str(target)]

    # ---------------------------------------------------- straight stream copy
    if recipe.video.codec == "copy":
        if trimmed:
            raise ConversionError(
                "A straight copy takes the whole master; use the lossless edited export for a section."
            )
        command = head + ["-i", str(source), "-map", "0", "-c", "copy", *tail]
        expected = Expected(
            recipe.container,
            probe.video_codec,
            probe.width,
            probe.height,
            probe.sar or Fraction(1),
            probe.pix_fmt,
            probe.frame_rate,
            False,
            None,
            None,
            probe.audio_codec if probe.has_audio else None,
            probe.sample_rate,
            probe.channels,
            duration,
            identical_to_source=True,
        )
        return Plan((tuple(command),), files, expected, (), (), tuple(notes), None)

    passthrough = recipe.passthrough()
    restoration = recipe.audio_restoration
    deinterlace = recipe.deinterlace.resolved(qtgmc_available)
    if recipe.deinterlace.method == "qtgmc" and deinterlace.method != "qtgmc":
        notes.append(f"QTGMC is not available on this computer, so {deinterlace.method.upper()} was used instead.")
    use_qtgmc = deinterlace.method == "qtgmc"
    interlaced = not deinterlace.active
    field_order = recipe.source.field_order

    # ---------------------------------------------------- audio timing
    speed = restoration.timing.speed()
    offset = restoration.timing.offset_ms / 1000
    audio_begin = start * float(speed) + offset
    delay_samples = 0
    if audio_begin < 0:
        delay_samples = round(-audio_begin / float(speed) * SAMPLE_RATE)
        audio_begin = 0.0
    audio_length = None
    if end is not None:
        audio_length = max(0.0, (duration - delay_samples / SAMPLE_RATE) * float(speed))
    separate_audio = probe.has_audio and (
        use_qtgmc or abs(audio_begin - start) > 1e-9 or (speed != 1 and end is not None)
    )

    # ---------------------------------------------------- inputs
    inputs: list[str] = []
    commands: list[tuple[str, ...]] = []
    if use_qtgmc:
        rate = probe.frame_rate
        first = round(start * rate) if start else None
        last = round(end * rate) if end is not None else None
        script = work_dir / (target.name + ".qtgmc.vpy")
        files[script] = qtgmc_script(source, deinterlace, field_order, start_frame=first, end_frame=last)
        commands.append(tuple(qtgmc_pipe_command(script, tools.vspipe)))
        inputs += ["-f", "yuv4mpegpipe", "-i", "pipe:0"]
        notes.append(
            "QTGMC reads the master as a constant-frame-rate clip; its picture is timed from the "
            "first frame of the chosen section."
        )
    else:
        inputs += [*window(start, duration if end is not None else None), "-i", str(source)]
    audio_input = 0
    if separate_audio:
        audio_input = 1
        inputs += [*window(audio_begin, audio_length), "-i", str(source)]
    next_input = 2 if separate_audio else 1

    # ---------------------------------------------------- chapters
    maps = ["-map", "0:v:0"]
    if probe.has_audio:
        maps += ["-map", f"{audio_input}:a:0"]
    maps += ["-sn", "-dn"]
    if spec.chapters:
        listing = work_dir / (target.name + ".chapters.txt")
        files[listing] = chapters_file(spec.chapters, start, duration)
        inputs += ["-f", "ffmetadata", "-i", str(listing)]
        maps += ["-map_metadata", "0" if not use_qtgmc else str(audio_input), "-map_chapters", str(next_input)]
    elif trimmed or use_qtgmc:
        maps += ["-map_chapters", "-1"]

    # ---------------------------------------------------- video
    source_geometry = Geometry(probe.width, probe.height, recipe.source.sar())
    source_rate = probe.frame_rate
    if passthrough:
        steps: list[Step] = []
        geometry = Geometry(probe.width, probe.height, probe.sar or recipe.source.sar())
        output_rate = source_rate
        video_options = ["-fps_mode", "passthrough"]
        pix_fmt = probe.pix_fmt
        colour = None
        tagged_order = None
    else:
        crop = recipe.video_restoration.crop
        geometry = output_geometry(
            probe.width,
            probe.height,
            source_geometry.sar,
            crop=(crop.left, crop.right, crop.top, crop.bottom),
            square_pixels=recipe.video.square_pixels,
            scale_height=recipe.video.scale_height,
        )
        colour = recipe.output_colour()
        steps = video_chain(
            recipe.video_restoration,
            deinterlace,
            field_order,
            source=source_geometry,
            output=geometry,
            pix_fmt=recipe.video.pix_fmt,
            source_colour=recipe.source.colour_tags(),
            output_colour=colour,
            already_progressive=use_qtgmc,
            source_pix_fmt=probe.pix_fmt if probe.pix_fmt else "yuv422p",
        )
        output_rate = source_rate * deinterlace.frames_per_frame()
        video_options = [
            "-vf",
            chain_text(steps),
            "-fps_mode",
            "cfr",
            "-r",
            f"{output_rate.numerator}/{output_rate.denominator}",
            *colour.output_options(),
        ]
        pix_fmt = recipe.video.pix_fmt
        tagged_order = field_order if interlaced and field_order in ("tff", "bff") else None
    lossy_interlaced = interlaced and not passthrough and not VIDEO_ENCODERS[recipe.video.codec]["lossless"]
    video_options += _video_encoder_options(recipe, lossy_interlaced, field_order)
    if passthrough:
        video_options += ["-pix_fmt", pix_fmt]

    # ---------------------------------------------------- audio
    audio_filters: list[str] = []
    audio_options: list[str] = []
    loudness_command = None
    if probe.has_audio:
        audio_filters = audio_chain(restoration, delay_samples=delay_samples)
        if audio_filters:
            audio_options += ["-af", ",".join(audio_filters)]
        audio_options += _audio_encoder_options(recipe)
        if restoration.loudness.enabled and restoration.loudness.measured is None:
            measuring = audio_chain(restoration, delay_samples=delay_samples, measure_loudness=True)
            loudness_command = (
                tools.ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-nostats",
                "-loglevel",
                "info",
                *window(audio_begin, audio_length),
                "-i",
                str(source),
                "-map",
                "0:a:0",
                "-vn",
                "-af",
                ",".join(measuring),
                "-f",
                "null",
                "-",
            )
    elif not restoration.is_neutral():
        notes.append("The master has no audio, so the audio settings were not used.")

    command = head + inputs + maps + video_options + audio_options + tail
    commands.append(tuple(command))

    expected = Expected(
        container=recipe.container,
        video_codec=VIDEO_ENCODERS[recipe.video.codec]["result"],
        width=geometry.width,
        height=geometry.height,
        sar=geometry.sar,
        pix_fmt=pix_fmt,
        frame_rate=output_rate,
        interlaced=interlaced,
        field_order=tagged_order,
        colour=colour,
        audio_codec=AUDIO_ENCODERS[recipe.audio.codec]["result"] if probe.has_audio else None,
        sample_rate=SAMPLE_RATE if probe.has_audio else 0,
        channels=2 if probe.has_audio else 0,
        duration=duration,
        identical_to_source=passthrough,
    )
    return Plan(tuple(commands), files, expected, tuple(steps), tuple(audio_filters), tuple(notes), loudness_command)
