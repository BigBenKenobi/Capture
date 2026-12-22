"""Conversion recipes: the complete, reproducible description of one kind of output.

A recipe says how a master is interpreted (standard, field order, shape,
colour), what restoration is applied, and how the result is encoded.  It is
plain data with a schema version; the same recipe applied to the same master
with the same FFmpeg build produces the same file.

Three output categories are kept strictly apart:

``preservation``
    A bit-faithful copy of the master's picture and sound: FFV1 or a straight
    stream copy, PCM audio, Matroska, the original interlacing, resolution and
    timing.  No restoration, cropping, resizing or audio processing is allowed.

``restored``
    A lossless or high-quality intermediate that carries restoration work.

``viewing``
    A compressed copy for televisions and computers.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import Any

from capture.conversion.colour import (
    DISPLAY_ASPECTS,
    KNOWN_MATRICES,
    KNOWN_PRIMARIES,
    KNOWN_RANGES,
    KNOWN_TRANSFERS,
    OUTPUT_COLOUR,
    STANDARDS,
    ColourTags,
    Geometry,
    output_geometry,
)
from capture.restoration.audio import AudioRestoration, audio_chain
from capture.restoration.deinterlace import Deinterlace
from capture.restoration.serialise import SettingsError, from_plain, to_plain
from capture.restoration.video import PIXEL_FORMATS, VideoRestoration, video_chain

KIND = "conversion-recipe"
VERSION = 1
CATEGORIES = ("preservation", "restored", "viewing")
FIELD_ORDER_CHOICES = ("tff", "bff", "unknown")

_X264_SPEEDS = ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"]
# FFmpeg encoder name -> how it is driven.  ``result`` is the codec name
# ffprobe reports for a finished file.
VIDEO_ENCODERS: dict[str, dict[str, Any]] = {
    "copy": dict(title="Copy (no re-encoding)", result=None, lossless=True),
    "ffv1": dict(
        title="FFV1 (lossless)",
        result="ffv1",
        lossless=True,
        pix_fmts=("yuv422p", "yuv420p", "yuv444p", "yuv422p10le", "yuv420p10le", "yuv444p10le"),
    ),
    "libx264": dict(
        title="H.264 (x264)",
        result="h264",
        lossless=False,
        quality="-crf",
        range=(10, 30),
        default=18,
        speeds=_X264_SPEEDS,
        speed_default="slow",
        pix_fmts=("yuv420p", "yuv422p", "yuv420p10le", "yuv422p10le"),
    ),
    # Fedora's stock FFmpeg ships this instead of x264.  It is driven by a fixed quantiser
    # (there is no CRF), encodes progressive 8-bit 4:2:0 only and has no speed presets.
    "libopenh264": dict(
        title="H.264 (OpenH264)",
        result="h264",
        lossless=False,
        quality="qp",
        range=(14, 36),
        default=22,
        speeds=["standard"],
        speed_default="standard",
        pix_fmts=("yuv420p",),
    ),
    "libx265": dict(
        title="H.265 (x265)",
        result="hevc",
        lossless=False,
        quality="-crf",
        range=(10, 32),
        default=20,
        speeds=_X264_SPEEDS,
        speed_default="slow",
        pix_fmts=("yuv420p", "yuv420p10le", "yuv422p10le"),
    ),
    "hevc_nvenc": dict(
        title="H.265 (NVIDIA)",
        result="hevc",
        lossless=False,
        quality="-cq",
        range=(14, 36),
        default=22,
        speeds=["p1", "p2", "p3", "p4", "p5", "p6", "p7"],
        speed_default="p6",
        pix_fmts=("yuv420p",),
    ),
    "libsvtav1": dict(
        title="AV1 (SVT-AV1)",
        result="av1",
        lossless=False,
        quality="-crf",
        range=(18, 45),
        default=28,
        speeds=[str(value) for value in range(0, 11)],
        speed_default="4",
        pix_fmts=("yuv420p", "yuv420p10le"),
    ),
}
AUDIO_ENCODERS: dict[str, dict[str, Any]] = {
    "copy": dict(title="Copy (no re-encoding)", result=None, lossless=True),
    "pcm_s16le": dict(title="PCM 16-bit (lossless)", result="pcm_s16le", lossless=True),
    "pcm_s24le": dict(title="PCM 24-bit (lossless)", result="pcm_s24le", lossless=True),
    "flac": dict(title="FLAC (lossless)", result="flac", lossless=True),
    "aac": dict(title="AAC", result="aac", lossless=False, bitrates=(96, 320)),
    "libopus": dict(title="Opus", result="opus", lossless=False, bitrates=(64, 256)),
}
OPENH264_NOTE = (
    "Encoding with OpenH264, the H.264 encoder in Fedora's stock FFmpeg. It plays everywhere x264 files do, "
    "but needs a noticeably bigger file for the same quality, has no speed setting and cannot be given an "
    "H.264 level."
)
CONTAINERS: dict[str, dict[str, Any]] = {
    "mkv": dict(title="MKV", format="matroska", video=set(VIDEO_ENCODERS), audio=set(AUDIO_ENCODERS)),
    "mp4": dict(
        title="MP4",
        format="mp4",
        video={"libx264", "libopenh264", "libx265", "hevc_nvenc", "libsvtav1"},
        audio={"aac", "libopus"},
    ),
}


class RecipeError(SettingsError):
    """A saved recipe could not be loaded."""


@dataclass(frozen=True)
class SourceInfo:
    """How the master is to be interpreted.  None of this alters the master."""

    standard: str = "PAL"
    # "unknown" is a real state: a recording whose field order has not been
    # established never silently inherits another tape's.
    field_order: str = "unknown"
    field_order_evidence: str = ""
    display_aspect: str = "4:3"
    # None means "the standard's usual colour tags", recorded as an assumption.
    colour: ColourTags | None = field(default=None, metadata={"kind": ColourTags})

    def colour_tags(self) -> ColourTags:
        return self.colour or STANDARDS[self.standard].colour

    def sar(self) -> Fraction:
        return STANDARDS[self.standard].sar(self.display_aspect)


@dataclass(frozen=True)
class VideoOutput:
    codec: str = "libx264"
    quality: int = 18
    speed: str = "slow"
    pix_fmt: str = "yuv420p"
    square_pixels: bool = False
    scale_height: int | None = field(default=None, metadata={"kind": "int"})
    # "source" keeps the source colour system; "bt709" converts the pixels.
    colour: str = "source"
    level: str = ""


@dataclass(frozen=True)
class AudioOutput:
    codec: str = "aac"
    bitrate_kbps: int = 192


@dataclass(frozen=True)
class Recipe:
    category: str = "viewing"
    profile: str = "custom"
    source: SourceInfo = field(default_factory=SourceInfo)
    deinterlace: Deinterlace = field(default_factory=Deinterlace)
    video_restoration: VideoRestoration = field(default_factory=VideoRestoration)
    audio_restoration: AudioRestoration = field(default_factory=AudioRestoration)
    video: VideoOutput = field(default_factory=VideoOutput)
    audio: AudioOutput = field(default_factory=AudioOutput)
    container: str = "mp4"

    # ------------------------------------------------------------ storage
    def to_dict(self) -> dict:
        return {"kind": KIND, "schema_version": VERSION, **to_plain(self)}

    @classmethod
    def from_dict(cls, data) -> Recipe:
        if not isinstance(data, dict):
            raise RecipeError("A recipe should be a group of settings.")
        if data.get("kind", KIND) != KIND:
            raise RecipeError(f"This is not a conversion recipe (it is marked {data.get('kind')!r}).")
        version = data.get("schema_version", VERSION)
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise RecipeError("The recipe has no usable version number.")
        if version > VERSION:
            raise RecipeError(
                f"This recipe was saved by a newer version of Capture (recipe version {version}; "
                f"this version understands up to {VERSION})."
            )
        try:
            return from_plain(cls, data, "recipe")
        except RecipeError:
            raise
        except SettingsError as error:
            raise RecipeError(str(error)) from error

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"

    @classmethod
    def from_json(cls, text: str) -> Recipe:
        try:
            return cls.from_dict(json.loads(text))
        except json.JSONDecodeError as error:
            raise RecipeError(f"The recipe is not valid JSON: {error}") from error

    def fingerprint(self) -> str:
        """A stable identifier for exactly these settings."""
        # Loading normalises number types (2 and 2.0 are the same setting).
        settled = Recipe.from_dict(self.to_dict()).to_dict()
        canonical = json.dumps(settled, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    # ------------------------------------------------------------ derived facts
    def with_source(self, **changes) -> Recipe:
        return replace(self, source=replace(self.source, **changes))

    def passthrough(self) -> bool:
        """True when picture and sound must reach the output untouched."""
        return self.category == "preservation"

    def output_colour(self) -> ColourTags:
        return OUTPUT_COLOUR.get(self.video.colour) or self.source.colour_tags()

    def source_geometry(self) -> Geometry:
        standard = STANDARDS[self.source.standard]
        return Geometry(standard.width, standard.height, self.source.sar())

    def output_geometry(self, source: Geometry | None = None) -> Geometry:
        source = source or self.source_geometry()
        crop = self.video_restoration.crop
        return output_geometry(
            source.width,
            source.height,
            source.sar,
            crop=(crop.left, crop.right, crop.top, crop.bottom),
            square_pixels=self.video.square_pixels,
            scale_height=self.video.scale_height,
        )

    def output_frame_rate(self, qtgmc_available: bool = False) -> Fraction:
        rate = STANDARDS[self.source.standard].frame_rate
        return rate * self.deinterlace.resolved(qtgmc_available).frames_per_frame()

    def stays_interlaced(self) -> bool:
        return not self.deinterlace.active

    # ------------------------------------------------------------ validation
    def problems(self) -> list[str]:
        """Everything that makes this recipe unusable, in plain language."""
        issues: list[str] = []
        video, audio, source = self.video, self.audio, self.source
        if self.category not in CATEGORIES:
            issues.append(f"Unknown output category {self.category!r}.")
        if source.standard not in STANDARDS:
            return issues + [f"Unknown video standard {source.standard!r}."]
        if source.display_aspect not in DISPLAY_ASPECTS:
            return issues + [f"Unknown display aspect {source.display_aspect!r}; use 4:3 or 16:9."]
        if source.field_order not in FIELD_ORDER_CHOICES:
            issues.append(f"Unknown field order {source.field_order!r}.")
        tags = source.colour_tags()
        if (
            tags.primaries not in KNOWN_PRIMARIES
            or tags.transfer not in KNOWN_TRANSFERS
            or tags.matrix not in KNOWN_MATRICES
            or tags.range not in KNOWN_RANGES
        ):
            issues.append("The source colour description uses a value Capture does not handle.")
        if video.colour not in OUTPUT_COLOUR:
            issues.append(f"Unknown output colour choice {video.colour!r}.")
        if video.codec not in VIDEO_ENCODERS:
            return issues + [f"Unknown video encoder {video.codec!r}."]
        if audio.codec not in AUDIO_ENCODERS:
            return issues + [f"Unknown audio encoder {audio.codec!r}."]
        if self.container not in CONTAINERS:
            return issues + [f"Unknown container {self.container!r}."]
        encoder = VIDEO_ENCODERS[video.codec]
        container = CONTAINERS[self.container]

        issues += self.deinterlace.problems() + self.video_restoration.problems() + self.audio_restoration.problems()

        if video.codec not in container["video"]:
            issues.append(f"{encoder['title']} video needs MKV.")
        if audio.codec not in container["audio"]:
            issues.append(f"{AUDIO_ENCODERS[audio.codec]['title']} audio needs MKV.")
        if video.codec != "copy":
            if video.pix_fmt not in PIXEL_FORMATS:
                issues.append(f"Unsupported pixel format {video.pix_fmt!r}.")
            elif video.pix_fmt not in encoder["pix_fmts"]:
                issues.append(f"{encoder['title']} cannot encode the {video.pix_fmt} pixel format.")
        if not encoder["lossless"]:
            low, high = encoder["range"]
            if not low <= video.quality <= high:
                issues.append(f"Quality for {encoder['title']} must be between {low} and {high}.")
            if video.speed not in encoder["speeds"]:
                issues.append(f"{encoder['title']} has no speed setting called {video.speed!r}.")
        bitrates = AUDIO_ENCODERS[audio.codec].get("bitrates")
        if bitrates and not bitrates[0] <= audio.bitrate_kbps <= bitrates[1]:
            issues.append(
                f"{AUDIO_ENCODERS[audio.codec]['title']} bitrate must be between {bitrates[0]} and {bitrates[1]} kbps."
            )

        if self.category == "preservation":
            issues += self._preservation_problems()
        else:
            if video.codec == "copy" or audio.codec == "copy":
                issues.append("Only a preservation copy may copy streams without re-encoding.")
            issues += self._processing_problems()
        if self.category == "restored":
            if not AUDIO_ENCODERS[audio.codec]["lossless"]:
                issues.append("A restored copy keeps lossless audio (PCM or FLAC).")
            if video.codec not in ("ffv1", "libx264", "libx265"):
                issues.append("A restored copy uses FFV1, or H.264/H.265 at high quality.")
            elif not encoder["lossless"] and video.quality > 16:
                issues.append("A restored copy in H.264/H.265 needs quality 16 or better (a lower number).")
        if self.category == "viewing" and video.codec == "ffv1":
            issues.append("A viewing copy uses H.264, H.265 or AV1; use a restored copy for FFV1.")
        return issues

    def _preservation_problems(self) -> list[str]:
        issues = []
        if self.video.codec not in ("copy", "ffv1"):
            issues.append("A preservation copy keeps FFV1 lossless video.")
        if self.audio.codec not in ("copy", "pcm_s16le"):
            issues.append("A preservation copy keeps 16-bit PCM audio.")
        if self.container != "mkv":
            issues.append("A preservation copy stays in Matroska (MKV).")
        if self.deinterlace.active:
            issues.append("A preservation copy keeps the original interlacing.")
        if not self.video_restoration.is_neutral():
            issues.append("A preservation copy carries no picture restoration, cropping or masking.")
        if not self.audio_restoration.is_neutral():
            issues.append("A preservation copy carries no audio processing or timing correction.")
        if self.video.square_pixels or self.video.scale_height or self.video.colour != "source":
            issues.append("A preservation copy keeps the captured resolution and colour.")
        if self.video.codec == "ffv1" and self.video.pix_fmt != "yuv422p":
            issues.append("A preservation copy keeps the captured 4:2:2 8-bit pixel format.")
        return issues

    def _processing_problems(self) -> list[str]:
        issues = []
        video = self.video
        interlaced = self.stays_interlaced()
        if self.deinterlace.active and self.source.field_order == "unknown":
            issues.append(
                "This recording's field order is not known yet. Establish it with the calibration "
                "tools (or choose it yourself) before deinterlacing."
            )
        if interlaced and not VIDEO_ENCODERS[video.codec]["lossless"] and video.codec != "libx264":
            issues.append("Keeping video interlaced needs H.264 (x264) or a lossless encoder.")
        if interlaced and video.codec == "libx264" and self.source.field_order == "unknown":
            issues.append(
                "Interlaced H.264 has to state a field order, and this recording's is not known yet. "
                "Establish it first, or deinterlace."
            )
        if interlaced and video.scale_height:
            issues.append("Interlaced video cannot be resized vertically; deinterlace it first.")
        if video.scale_height and not video.square_pixels:
            issues.append("Resizing needs square-pixel output.")
        if video.scale_height is not None and not (240 <= video.scale_height <= 2160 and video.scale_height % 2 == 0):
            issues.append("The output height must be an even number between 240 and 2160.")
        if not self.video_restoration.problems():
            try:
                geometry = self.output_geometry()
            except ValueError as error:
                issues.append(str(error))
            else:
                _, horizontal, vertical = PIXEL_FORMATS.get(video.pix_fmt, (8, 2, 2))
                multiple = vertical * (2 if interlaced else 1)
                if geometry.width % horizontal or geometry.height % multiple:
                    issues.append(
                        f"With these crops the picture would be {geometry.width}x{geometry.height}; "
                        f"the height must divide by {multiple} for this output format."
                    )
        return issues

    def warnings(self) -> list[str]:
        """Things worth telling the person that do not stop the conversion."""
        notes = []
        standard = STANDARDS.get(self.source.standard)
        if standard and not standard.supported:
            notes.append(f"{standard.name} is designed for but has not been verified on real hardware.")
        if self.source.colour is None and not self.passthrough():
            notes.append(
                f"The master carries no colour description; it is treated as standard {self.source.standard} colour."
            )
        if self.stays_interlaced() and self.source.field_order == "unknown" and not self.passthrough():
            notes.append("The field order is unknown, so the output is not labelled with one.")
        if self.video.codec == "libopenh264":
            notes.append(OPENH264_NOTE)
        loudness = self.audio_restoration.loudness
        if (
            loudness.enabled
            and self.audio_restoration.limiter.enabled
            and self.audio_restoration.limiter.ceiling_db < loudness.true_peak_db
        ):
            notes.append(
                "The limiter ceiling is below the loudness true-peak target, so loud passages will be limited."
            )
        return notes

    # ------------------------------------------------------------ requirements
    def required_encoders(self) -> set[str]:
        return {codec for codec in (self.video.codec, self.audio.codec) if codec != "copy"}

    def required_filters(self, qtgmc_available: bool = False) -> set[str]:
        """Names of the FFmpeg filters this recipe uses."""
        if self.passthrough():
            return set()
        deinterlace = self.deinterlace.resolved(qtgmc_available)
        order = self.source.field_order if self.source.field_order != "unknown" else "tff"
        source = self.source_geometry()
        steps = video_chain(
            self.video_restoration,
            deinterlace,
            order,
            source=source,
            output=self.output_geometry(source),
            pix_fmt=self.video.pix_fmt,
            source_colour=self.source.colour_tags(),
            output_colour=self.output_colour(),
            already_progressive=deinterlace.method == "qtgmc",
        )
        names = {step.filter.split("=", 1)[0] for step in steps}
        names |= {text.split("=", 1)[0] for text in audio_chain(self.audio_restoration, delay_samples=1)}
        return names
