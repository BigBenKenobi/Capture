"""Check a finished output against what its recipe promised.

A conversion is only reported as complete after its file has been examined:
the container, codecs, frame size, pixel and display aspect ratio, frame rate,
interlacing flag, colour tags, audio layout and duration are compared with the
plan, the whole file is decoded to prove it is readable, and lossless outputs
are compared hash-for-hash with the same section of the master.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from capture.conversion.capabilities import Tools
from capture.conversion.command import ConversionError, Expected, probe_json

CONTAINER_NAMES = {"mkv": "matroska", "mp4": "mp4"}
INTERLACED_FLAGS = {"tff": {"tt", "tb"}, "bff": {"bb", "bt"}}
DURATION_TOLERANCE = 0.25


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: str


@dataclass
class ValidationReport:
    path: str
    checks: list[Check] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(check.passed for check in self.checks)

    def failures(self) -> list[Check]:
        return [check for check in self.checks if not check.passed]

    def summary(self) -> str:
        if self.passed:
            return f"All {len(self.checks)} checks passed."
        return "; ".join(f"{check.name}: {check.detail}" for check in self.failures())

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "passed": self.passed,
            "checks": [{"name": c.name, "passed": c.passed, "detail": c.detail} for c in self.checks],
        }

    def add(self, name: str, passed: bool, detail: str) -> None:
        self.checks.append(Check(name, bool(passed), detail))

    def compare(self, name: str, actual, wanted) -> None:
        self.add(name, actual == wanted, f"{actual}" if actual == wanted else f"found {actual}, expected {wanted}")


def _ratio(text) -> Fraction | None:
    try:
        value = Fraction(str(text).replace(":", "/"))
        return value if value > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def decode_errors(path: Path | str, tools: Tools | None = None, timeout: float | None = None) -> str:
    """Decode every stream completely; return FFmpeg's error text ('' when clean)."""
    tools = tools or Tools.from_environment()
    result = subprocess.run(
        [tools.ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-i", str(path), "-map", "0", "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    text = result.stderr.strip()
    if result.returncode != 0 and not text:
        text = f"FFmpeg exited with status {result.returncode}"
    return text


def content_hashes(
    path: Path | str,
    tools: Tools | None = None,
    *,
    start: float = 0.0,
    duration: float | None = None,
    timeout: float | None = None,
) -> dict:
    """SHA-256 of the decoded picture and of the decoded sound, e.g. ``{"v": "...", "a": "..."}``."""
    tools = tools or Tools.from_environment()
    command = [tools.ffmpeg, "-hide_banner", "-nostdin", "-v", "error"]
    if start > 0:
        command += ["-ss", f"{start:.6f}"]
    if duration is not None:
        command += ["-t", f"{duration:.6f}"]
    command += ["-i", str(path), "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "rawvideo", "-c:a", "pcm_s16le"]
    command += ["-fps_mode", "passthrough", "-f", "streamhash", "-hash", "sha256", "-"]
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines()
        raise ConversionError(f"{Path(path).name} could not be decoded: {lines[-1] if lines else 'FFmpeg failed'}")
    hashes = {}
    for line in result.stdout.splitlines():
        parts = line.strip().split(",", 2)
        if len(parts) == 3 and "=" in parts[2]:
            hashes[parts[1]] = parts[2].split("=", 1)[1]
    return hashes


def validate_output(
    path: Path | str,
    expected: Expected,
    tools: Tools | None = None,
    *,
    decode: bool = True,
    source: Path | str | None = None,
    source_start: float = 0.0,
    source_duration: float | None = None,
) -> ValidationReport:
    """Examine ``path`` and report every check, passed or failed.

    ``source`` (with the section that was exported) enables the hash-for-hash
    comparison for outputs that must be identical to the master.
    """
    tools = tools or Tools.from_environment()
    path = Path(path)
    report = ValidationReport(str(path))
    if not path.is_file() or path.stat().st_size == 0:
        report.add("file", False, "the output file is missing or empty")
        return report
    try:
        data = probe_json(path, tools)
    except ConversionError as error:
        report.add("readable", False, str(error))
        return report
    report.add("readable", True, "ffprobe reads the file")

    container = data.get("format", {})
    wanted_container = CONTAINER_NAMES[expected.container]
    names = container.get("format_name", "")
    report.add(
        "container", wanted_container in names.split(","), names if wanted_container in names else f"found {names}"
    )

    streams = data.get("streams", [])
    videos = [stream for stream in streams if stream.get("codec_type") == "video"]
    audios = [stream for stream in streams if stream.get("codec_type") == "audio"]
    report.compare("video streams", len(videos), 1)
    if videos:
        video = videos[0]
        report.compare("video codec", video.get("codec_name"), expected.video_codec)
        report.compare(
            "frame size", f"{video.get('width')}x{video.get('height')}", f"{expected.width}x{expected.height}"
        )
        sar = _ratio(video.get("sample_aspect_ratio")) or Fraction(1)
        report.compare("pixel aspect ratio", str(sar), str(Fraction(expected.sar)))
        dar = Fraction(int(video.get("width") or 1), int(video.get("height") or 1)) * sar
        wanted_dar = Fraction(expected.width, expected.height) * Fraction(expected.sar)
        report.compare("display aspect ratio", str(dar), str(wanted_dar))
        report.compare("pixel format", video.get("pix_fmt"), expected.pix_fmt)
        rate = _ratio(video.get("avg_frame_rate")) or _ratio(video.get("r_frame_rate"))
        close = rate is not None and abs(rate - expected.frame_rate) <= expected.frame_rate / 500
        found_rate, wanted_rate = float(rate or 0), float(expected.frame_rate)
        report.add(
            "frame rate",
            close,
            f"{found_rate:.3f} fps" if close else f"found {found_rate:.3f} fps, expected {wanted_rate:.3f}",
        )
        flag = video.get("field_order", "unknown")
        if expected.identical_to_source:
            pass  # A faithful copy keeps whatever flag the master has.
        elif not expected.interlaced:
            report.add(
                "interlacing flag",
                flag in ("progressive", "unknown"),
                "progressive" if flag in ("progressive", "unknown") else f"found {flag}, expected progressive",
            )
        elif expected.field_order:
            accepted = INTERLACED_FLAGS[expected.field_order]
            report.add(
                "interlacing flag",
                flag in accepted,
                flag if flag in accepted else f"found {flag}, expected {expected.field_order}",
            )
        if expected.colour is not None:
            tags = expected.colour
            report.compare("colour matrix", video.get("color_space"), tags.matrix)
            report.compare("colour primaries", video.get("color_primaries"), tags.primaries)
            report.compare("transfer characteristics", video.get("color_transfer"), tags.transfer)
            report.compare("colour range", video.get("color_range"), tags.range)

    if expected.audio_codec is None:
        report.compare("audio streams", len(audios), 0)
    else:
        report.add("audio streams", len(audios) >= 1, f"{len(audios)}" if audios else "the output has no audio")
        if audios:
            audio = audios[0]
            report.compare("audio codec", audio.get("codec_name"), expected.audio_codec)
            report.compare("sample rate", str(audio.get("sample_rate")), str(expected.sample_rate))
            report.compare("audio channels", audio.get("channels"), expected.channels)

    try:
        duration = float(container.get("duration"))
    except (TypeError, ValueError):
        duration = 0.0
    near = abs(duration - expected.duration) <= DURATION_TOLERANCE
    report.add(
        "duration",
        near,
        f"{duration:.3f} s" if near else f"found {duration:.3f} s, expected {expected.duration:.3f} s",
    )

    if decode:
        errors = decode_errors(path, tools)
        report.add("decodes cleanly", not errors, "every frame and sample decodes" if not errors else errors[-300:])

    if expected.identical_to_source and source is not None:
        try:
            original = content_hashes(source, tools, start=source_start, duration=source_duration)
            copy = content_hashes(path, tools)
        except ConversionError as error:
            report.add("identical to master", False, str(error))
        else:
            same = bool(original) and original == copy
            report.add(
                "identical to master",
                same,
                "decoded picture and sound match the master exactly"
                if same
                else "the decoded content differs from the master",
            )
    return report
