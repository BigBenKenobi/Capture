"""Which external tools are present and what the installed FFmpeg can do.

Conversion never assumes an encoder or filter exists.  The capabilities are
read from FFmpeg itself, and a recipe that needs something missing is reported
in plain language before any work starts.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field, replace

from capture.conversion.recipe import AUDIO_ENCODERS, VIDEO_ENCODERS, Recipe

MINIMUM_FFMPEG = (7, 1)
# How far to move an x264 CRF to get an OpenH264 quantiser of at least the same quality.
# Measured on noisy PAL test material; it errs towards quality, so files come out larger.
OPENH264_QUALITY_OFFSET = 4
FULL_FFMPEG_ADVICE = (
    "Fedora's stock FFmpeg (ffmpeg-free) leaves it out. The full FFmpeg from RPM Fusion includes it: "
    "enable the RPM Fusion free repository, then run 'sudo dnf swap ffmpeg-free ffmpeg --allowerasing'."
)


@dataclass(frozen=True)
class Tools:
    """Paths of the external programs.  Environment variables override the defaults."""

    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    vspipe: str = "vspipe"

    @classmethod
    def from_environment(cls) -> Tools:
        return cls(
            os.environ.get("CAPTURE_FFMPEG", "ffmpeg"),
            os.environ.get("CAPTURE_FFPROBE", "ffprobe"),
            os.environ.get("CAPTURE_VSPIPE", "vspipe"),
        )


@dataclass(frozen=True)
class Capabilities:
    version_text: str = ""
    version: tuple[int, ...] = ()
    configuration: str = ""
    encoders: frozenset[str] = field(default_factory=frozenset)
    filters: frozenset[str] = field(default_factory=frozenset)
    error: str = ""

    @property
    def available(self) -> bool:
        return not self.error

    def missing(self, recipe: Recipe, qtgmc_available: bool = False) -> list[str]:
        """What this recipe needs that the installed FFmpeg lacks."""
        if self.error:
            return [self.error]
        issues = []
        titles = {**VIDEO_ENCODERS, **AUDIO_ENCODERS}
        for encoder in sorted(recipe.required_encoders() - self.encoders):
            issue = f"The installed FFmpeg has no {titles[encoder]['title']} encoder ({encoder})."
            if encoder in ("libx264", "libx265"):
                issue += " " + FULL_FFMPEG_ADVICE
                others = [
                    titles[name]["title"] for name in ("libx264", "libopenh264", "libsvtav1") if name in self.encoders
                ]
                if others:
                    issue += " Or choose an encoder this FFmpeg has: " + ", ".join(others) + "."
            issues.append(issue)
        if not recipe.problems():
            for name in sorted(recipe.required_filters(qtgmc_available) - self.filters):
                issues.append(f"The installed FFmpeg has no '{name}' filter, which these settings need.")
        return issues

    def adapt(self, recipe: Recipe) -> tuple[Recipe, list[str]]:
        """Swap x264 for OpenH264 where x264 is missing and OpenH264 can do the same job.

        Returns the recipe to run and plain-language notes on what changed.  Only a
        progressive 8-bit 4:2:0 viewing copy is swapped: OpenH264 cannot encode
        interlaced, 4:2:2 or 10-bit video, and there is no stand-in for H.265.
        """
        video = recipe.video
        if (
            self.error
            or video.codec != "libx264"
            or "libx264" in self.encoders
            or "libopenh264" not in self.encoders
            or recipe.category != "viewing"
            or video.pix_fmt != "yuv420p"
            or recipe.stays_interlaced()
        ):
            return recipe, []
        low, high = VIDEO_ENCODERS["libopenh264"]["range"]
        quality = min(high, max(low, video.quality + OPENH264_QUALITY_OFFSET))
        swapped = replace(
            recipe, video=replace(video, codec="libopenh264", quality=quality, speed="standard", level="")
        )
        note = (
            "This FFmpeg has no x264, so the H.264 video is encoded with OpenH264 instead "
            f"(quality {quality}). The file plays in the same places but is noticeably bigger for the same "
            "quality. For x264: " + FULL_FFMPEG_ADVICE[FULL_FFMPEG_ADVICE.index("The full") :]
        )
        return swapped, [note]

    def usable_video_encoders(self) -> list[str]:
        return [name for name in VIDEO_ENCODERS if name == "copy" or name in self.encoders]


def parse_version(text: str) -> tuple[int, ...]:
    match = re.search(r"ffmpeg version \D*(\d+(?:\.\d+)*)", text)
    return tuple(int(part) for part in match.group(1).split(".")) if match else ()


def _run(command: list[str]) -> str:
    return subprocess.run(command, capture_output=True, text=True, timeout=30, check=True).stdout


_DETECTED: dict[tuple, Capabilities] = {}


def _identity(program: str) -> tuple:
    """Which file a program name runs right now, so a replaced or upgraded FFmpeg is asked again."""
    path = shutil.which(program)
    if not path:
        return (program, None)
    try:
        status = os.stat(path)
    except OSError:
        return (program, path)
    return (program, os.path.realpath(path), status.st_mtime_ns, status.st_size)


def forget() -> None:
    """Drop the remembered answers (for tests, and after FFmpeg is changed while the app runs)."""
    _DETECTED.clear()


def detect(tools: Tools | None = None, *, refresh: bool = False) -> Capabilities:
    """Ask FFmpeg what it supports.  Never raises: problems are returned in ``error``.

    FFmpeg is launched three times, which can take seconds, so a working answer is
    remembered for the rest of the process and reused for the same program files.
    Failures are never remembered.
    """
    tools = tools or Tools.from_environment()
    key = (_identity(tools.ffmpeg), _identity(tools.ffprobe))
    if refresh or key not in _DETECTED:
        found = _detect(tools)
        if found.error:
            _DETECTED.pop(key, None)
            return found
        _DETECTED[key] = found
    return _DETECTED[key]


def _detect(tools: Tools) -> Capabilities:
    if not shutil.which(tools.ffmpeg):
        return Capabilities(error=f"FFmpeg was not found ({tools.ffmpeg}). Install FFmpeg to convert recordings.")
    if not shutil.which(tools.ffprobe):
        return Capabilities(error=f"ffprobe was not found ({tools.ffprobe}). It is installed with FFmpeg.")
    try:
        version_text = _run([tools.ffmpeg, "-hide_banner", "-version"])
        encoders = _run([tools.ffmpeg, "-hide_banner", "-encoders"])
        filters = _run([tools.ffmpeg, "-hide_banner", "-filters"])
    except (OSError, subprocess.SubprocessError) as error:
        return Capabilities(error=f"FFmpeg could not be run: {error}")
    lines = version_text.splitlines()
    configuration = next((line for line in lines if line.startswith("configuration:")), "")
    encoder_names = frozenset(re.findall(r"^\s[VAS][A-Z.]{5}\s+(\S+)", encoders, flags=re.M))
    filter_names = frozenset(re.findall(r"^\s[T.][S.][C.]?\s+(\S+)\s+\S+->\S+", filters, flags=re.M))
    return Capabilities(
        version_text=lines[0] if lines else "",
        version=parse_version(version_text),
        configuration=configuration,
        encoders=encoder_names,
        filters=filter_names,
    )
