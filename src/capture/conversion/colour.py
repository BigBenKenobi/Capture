"""Video standards, colour tagging and picture geometry for derived outputs.

Nothing here touches a preservation master.  These helpers describe how a
master should be *interpreted* (its standard, pixel shape and colour system)
and work out the frame size, pixel aspect ratio and colour tags a derived file
must carry so that it plays with the right shape and colour.

Colour is never assumed to be one fixed configuration: every recipe records
the tags the source was interpreted with and the tags the output was given,
and :mod:`capture.conversion.validate` checks the finished file against them.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction


@dataclass(frozen=True)
class ColourTags:
    """Colour description using FFmpeg's names."""

    primaries: str = "bt470bg"
    transfer: str = "smpte170m"
    matrix: str = "bt470bg"
    range: str = "tv"

    def tag_filter(self) -> str:
        """Label frames with these tags without changing any pixel."""
        return (
            f"setparams=color_primaries={self.primaries}:color_trc={self.transfer}:"
            f"colorspace={self.matrix}:range={self.range}"
        )

    def output_options(self) -> list[str]:
        return [
            "-color_primaries",
            self.primaries,
            "-color_trc",
            self.transfer,
            "-colorspace",
            self.matrix,
            "-color_range",
            self.range,
        ]


# Standard-definition colour systems.  BT.601 shares one transfer curve
# (FFmpeg: smpte170m) between the 625-line and 525-line systems; the primaries
# and matrix names differ.  "bt470bg" as a *transfer* means gamma 2.8, which
# players render visibly wrong, so it is deliberately not used.
BT601_625 = ColourTags("bt470bg", "smpte170m", "bt470bg", "tv")
BT601_525 = ColourTags("smpte170m", "smpte170m", "smpte170m", "tv")
BT709 = ColourTags("bt709", "bt709", "bt709", "tv")

OUTPUT_COLOUR = {"source": None, "bt709": BT709}
KNOWN_PRIMARIES = {"bt470bg", "smpte170m", "bt709", "bt470m", "smpte240m"}
KNOWN_TRANSFERS = {"smpte170m", "bt709", "bt470bg", "gamma22", "gamma28", "smpte240m"}
KNOWN_MATRICES = {"bt470bg", "smpte170m", "bt709", "smpte240m"}
KNOWN_RANGES = {"tv", "pc"}


@dataclass(frozen=True)
class VideoStandard:
    name: str
    width: int
    height: int
    frame_rate: Fraction
    sar_4x3: Fraction
    sar_16x9: Fraction
    colour: ColourTags
    mains_hz: int
    # True only once the standard has been verified on physical hardware.
    supported: bool

    def sar(self, display_aspect: str) -> Fraction:
        if display_aspect == "4:3":
            return self.sar_4x3
        if display_aspect == "16:9":
            return self.sar_16x9
        raise ValueError(f"Unknown display aspect {display_aspect!r}; use 4:3 or 16:9.")


# Pixel aspect ratios follow the capture engine's convention that the full
# 720-sample line fills the 4:3 (or 16:9) frame: 720 x 16/15 = 768 = 576 x 4/3.
STANDARDS = {
    "PAL": VideoStandard("PAL", 720, 576, Fraction(25), Fraction(16, 15), Fraction(64, 45), BT601_625, 50, True),
    "NTSC": VideoStandard(
        "NTSC", 720, 480, Fraction(30000, 1001), Fraction(8, 9), Fraction(32, 27), BT601_525, 60, False
    ),
    "SECAM": VideoStandard("SECAM", 720, 576, Fraction(25), Fraction(16, 15), Fraction(64, 45), BT601_625, 50, False),
}
DISPLAY_ASPECTS = ("4:3", "16:9")


def conversion_filter(source: ColourTags, target: ColourTags) -> str:
    """Convert pixel values from one colour system to another (not just retag)."""
    return (
        f"colorspace=iprimaries={source.primaries}:itrc={source.transfer}:ispace={source.matrix}:"
        f"irange={source.range}:primaries={target.primaries}:trc={target.transfer}:"
        f"space={target.matrix}:range={target.range}"
    )


@dataclass(frozen=True)
class Geometry:
    width: int
    height: int
    sar: Fraction

    @property
    def dar(self) -> Fraction:
        return Fraction(self.width, self.height) * self.sar


def _even(value: Fraction) -> int:
    return max(2, 2 * round(value / 2))


def output_geometry(
    width: int,
    height: int,
    sar: Fraction,
    *,
    crop: tuple[int, int, int, int] = (0, 0, 0, 0),
    square_pixels: bool = False,
    scale_height: int | None = None,
) -> Geometry:
    """Frame size and pixel shape after cropping and optional square-pixel scaling.

    ``crop`` is (left, right, top, bottom).  Cropping keeps the pixel shape, so
    the picture is never stretched: removing lines makes the frame shorter.
    Square-pixel output resamples the width (and, with ``scale_height``, the
    height) so each pixel is 1:1 and the picture keeps its true shape.
    """
    left, right, top, bottom = crop
    cropped_width, cropped_height = width - left - right, height - top - bottom
    if cropped_width < 16 or cropped_height < 16:
        raise ValueError("Cropping leaves no picture.")
    if not square_pixels:
        if scale_height:
            raise ValueError("Resizing needs square-pixel output.")
        return Geometry(cropped_width, cropped_height, Fraction(sar))
    out_height = scale_height or cropped_height
    out_width = _even(Fraction(cropped_width) * sar * out_height / cropped_height)
    return Geometry(out_width, _even(Fraction(out_height)), Fraction(1))
