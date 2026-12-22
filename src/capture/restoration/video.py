"""Video restoration settings and the FFmpeg filter chain that applies them.

Every setting has a neutral default that adds no filter at all, so an untouched
:class:`VideoRestoration` leaves the picture exactly as captured.  The chain is
always built in one fixed, documented order (:data:`FILTER_ORDER`), which is
what makes a saved recipe reproduce the same output later.

Order and why:

1. Tag the field order.  The capture driver flags frames as progressive, so
   the measured order is stated explicitly before anything looks at fields.
2. Crop.  Unwanted edges (and the lines to be masked, such as head-switching
   noise) are removed first so no later filter smears them into the picture.
   Top and bottom crops are even, which keeps the two fields in order.
3. Deinterlace, on the untouched fields.
4. Raise the working bit depth when the output is deeper than 8 bits, so
   noise reduction and level changes do not band.
5. Chroma shift, noise reduction, then sharpening last of the spatial filters
   so it does not amplify noise that is about to be removed.  When the video
   stays interlaced these run on each field separately.
6. Levels and colour (one lookup table: black/white points, brightness,
   contrast, gamma, saturation, colour balance).
7. Put masked edges back as borders, so the frame keeps its size.
8. Optional colour-system conversion, resize to square pixels, pixel format.
9. State the pixel shape and colour tags.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction

from capture.conversion.colour import ColourTags, Geometry, conversion_filter
from capture.restoration.deinterlace import FIELD_ORDERS, Deinterlace, ffmpeg_filter

FILTER_ORDER = (
    "field-order",
    "crop",
    "deinterlace",
    "bit-depth",
    "chroma-shift",
    "denoise",
    "sharpen",
    "levels",
    "borders",
    "colour-conversion",
    "resize",
    "pixel-format",
    "aspect",
    "colour-tags",
)

# pixel format -> (bit depth, horizontal chroma divisor, vertical chroma divisor)
PIXEL_FORMATS = {
    "yuv420p": (8, 2, 2),
    "yuv422p": (8, 2, 1),
    "yuv444p": (8, 1, 1),
    "yuv420p10le": (10, 2, 2),
    "yuv422p10le": (10, 2, 1),
    "yuv444p10le": (10, 1, 1),
}
BORDER_MODES = ("black", "mirror")
_OFF = 0.0001  # hqdn3d treats 0 as "use the default"; this is bit-exact pass-through.


def _n(value: float) -> str:
    return format(float(value), ".6g")


@dataclass(frozen=True)
class Edges:
    """Pixels at each edge of the frame."""

    top: int = 0
    bottom: int = 0
    left: int = 0
    right: int = 0

    def any(self) -> bool:
        return bool(self.top or self.bottom or self.left or self.right)

    def __add__(self, other: Edges) -> Edges:
        return Edges(self.top + other.top, self.bottom + other.bottom, self.left + other.left, self.right + other.right)

    def problems(self, label: str) -> list[str]:
        values = (self.top, self.bottom, self.left, self.right)
        if any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in values):
            return [f"{label} sizes must be whole numbers of zero or more."]
        issues = []
        if self.top % 2 or self.bottom % 2:
            issues.append(f"{label} top and bottom by even line counts so the two fields stay in order.")
        if self.left % 2 or self.right % 2:
            issues.append(f"{label} left and right by even pixel counts.")
        return issues


@dataclass(frozen=True)
class ChromaShift:
    """Move the colour relative to the brightness, in chroma samples.

    VHS colour usually sits slightly right of and below the luma.  Positive
    values move the colour right / down, so a typical correction is negative.
    With 4:2:2 video one horizontal chroma sample is two picture pixels.
    """

    horizontal: int = 0
    vertical: int = 0

    def any(self) -> bool:
        return bool(self.horizontal or self.vertical)

    def filter(self) -> str:
        return (
            f"chromashift=cbh={self.horizontal}:crh={self.horizontal}:cbv={self.vertical}:"
            f"crv={self.vertical}:edge=smear"
        )


@dataclass(frozen=True)
class Denoise:
    """Noise reduction strengths (0 is off; 2-4 is light, above 8 is heavy)."""

    luma_spatial: float = 0.0
    chroma_spatial: float = 0.0
    luma_temporal: float = 0.0
    chroma_temporal: float = 0.0

    def any(self) -> bool:
        return any((self.luma_spatial, self.chroma_spatial, self.luma_temporal, self.chroma_temporal))

    def filter(self) -> str:
        values = (self.luma_spatial, self.chroma_spatial, self.luma_temporal, self.chroma_temporal)
        return "hqdn3d=" + ":".join(_n(max(value, _OFF)) for value in values)


@dataclass(frozen=True)
class Levels:
    """Brightness and colour adjustments, applied as one exact lookup table.

    ``black`` and ``white`` are the 8-bit video levels in the source that
    should become reference black (16) and reference white (235).
    ``temperature`` runs from -1 (cooler, bluer) to 1 (warmer); ``tint`` from
    -1 (greener) to 1 (more magenta).
    """

    black: float = 16.0
    white: float = 235.0
    brightness: float = 0.0
    contrast: float = 1.0
    gamma: float = 1.0
    saturation: float = 1.0
    temperature: float = 0.0
    tint: float = 0.0

    def luma_changed(self) -> bool:
        return (self.black, self.white, self.brightness, self.contrast, self.gamma) != (16.0, 235.0, 0.0, 1.0, 1.0)

    def chroma_changed(self) -> bool:
        return (self.saturation, self.temperature, self.tint) != (1.0, 0.0, 0.0)

    def any(self) -> bool:
        return self.luma_changed() or self.chroma_changed()

    def chroma_offsets(self) -> tuple[float, float]:
        """(Cb, Cr) offsets in 8-bit code values for the colour balance."""
        return (-10.0 * self.temperature + 8.0 * self.tint, 10.0 * self.temperature + 8.0 * self.tint)

    def filter(self) -> str:
        parts = []
        if self.luma_changed():
            normalised = f"((val-minval)*219/(maxval-minval)+16-{_n(self.black)})/{_n(self.white - self.black)}"
            adjusted = f"({normalised}-0.5)*{_n(self.contrast)}+0.5+{_n(self.brightness)}"
            parts.append("y='minval+(maxval-minval)*pow(max(0,min(1," + adjusted + f")),{_n(1 / self.gamma)})'")
        if self.chroma_changed():
            for plane, offset in zip("uv", self.chroma_offsets(), strict=True):
                parts.append(
                    f"{plane}='max(minval,min(maxval,(val-(maxval+minval)/2)*{_n(self.saturation)}"
                    f"+(maxval+minval)/2+{_n(offset)}*(maxval-minval)/224))'"
                )
        return "lutyuv=" + ":".join(parts)

    def problems(self) -> list[str]:
        issues = []
        if not 0 <= self.black < self.white <= 255:
            issues.append("The black level must be below the white level, both between 0 and 255.")
        elif self.white - self.black < 32:
            issues.append("The black and white levels are too close together.")
        for name, low, high in (
            ("brightness", -0.5, 0.5),
            ("contrast", 0.25, 4.0),
            ("gamma", 0.25, 4.0),
            ("saturation", 0.0, 4.0),
            ("temperature", -1.0, 1.0),
            ("tint", -1.0, 1.0),
        ):
            if not low <= getattr(self, name) <= high:
                issues.append(f"{name.capitalize()} must be between {low:g} and {high:g}.")
        return issues


@dataclass(frozen=True)
class Sharpen:
    """Controlled luma-only sharpening (unsharp mask).  0 is off; 0.3-0.6 is gentle."""

    amount: float = 0.0
    radius: int = 5

    def any(self) -> bool:
        return bool(self.amount)

    def filter(self) -> str:
        return f"unsharp=lx={self.radius}:ly={self.radius}:la={_n(self.amount)}:cx={self.radius}:cy={self.radius}:ca=0"

    def problems(self) -> list[str]:
        issues = []
        if not 0 <= self.amount <= 1.5:
            issues.append("Sharpening must be between 0 and 1.5.")
        if self.radius not in (3, 5, 7):
            issues.append("The sharpening radius must be 3, 5 or 7.")
        return issues


@dataclass(frozen=True)
class VideoRestoration:
    crop: Edges = field(default_factory=Edges)
    # Edges replaced by a border while the frame keeps its size.  The bottom
    # mask is how head-switching noise is hidden.
    mask: Edges = field(default_factory=Edges)
    border: str = "black"
    chroma_shift: ChromaShift = field(default_factory=ChromaShift)
    denoise: Denoise = field(default_factory=Denoise)
    levels: Levels = field(default_factory=Levels)
    sharpen: Sharpen = field(default_factory=Sharpen)

    def is_neutral(self) -> bool:
        return self == VideoRestoration()

    def problems(self) -> list[str]:
        issues = self.crop.problems("Crop") + self.mask.problems("Mask")
        if self.border not in BORDER_MODES:
            issues.append(f"Unknown border mode {self.border!r}; use black or mirror.")
        if any(
            value < 0 or value > 32
            for value in (
                self.denoise.luma_spatial,
                self.denoise.chroma_spatial,
                self.denoise.luma_temporal,
                self.denoise.chroma_temporal,
            )
        ):
            issues.append("Noise reduction strengths must be between 0 and 32.")
        if abs(self.chroma_shift.horizontal) > 16 or abs(self.chroma_shift.vertical) > 16:
            issues.append("Chroma shift must be between -16 and 16.")
        return issues + self.levels.problems() + self.sharpen.problems()


RESETTABLE = ("crop", "mask", "chroma_shift", "denoise", "levels", "sharpen")


def reset_filter(restoration: VideoRestoration, name: str) -> VideoRestoration:
    """Return the settings with one group put back to its neutral default."""
    if name not in RESETTABLE:
        raise ValueError(f"Unknown filter group {name!r}.")
    from dataclasses import replace

    return replace(restoration, **{name: getattr(VideoRestoration(), name)})


@dataclass(frozen=True)
class Step:
    """One link of the chain: which stage it belongs to and the FFmpeg filter."""

    stage: str
    filter: str


def video_chain(
    restoration: VideoRestoration,
    deinterlace: Deinterlace,
    field_order: str,
    *,
    source: Geometry,
    output: Geometry,
    pix_fmt: str,
    source_colour: ColourTags,
    output_colour: ColourTags,
    already_progressive: bool = False,
    source_pix_fmt: str = "yuv422p",
) -> list[Step]:
    """Build the ordered filter chain for one output.

    ``deinterlace`` must already be resolved to a method that FFmpeg runs
    itself, unless ``already_progressive`` is set because the frames arrive
    deinterlaced (the QTGMC pipe).  ``output`` comes from
    :func:`capture.conversion.colour.output_geometry` for the same crop.
    """
    if pix_fmt not in PIXEL_FORMATS:
        raise ValueError(f"Unsupported pixel format {pix_fmt!r}.")
    r = restoration
    interlaced = not already_progressive and not deinterlace.active
    known_order = field_order in FIELD_ORDERS
    steps: list[Step] = []

    if not already_progressive and known_order:
        steps.append(Step("field-order", f"setfield={field_order}"))

    removed = r.crop + r.mask
    inner_width = source.width - removed.left - removed.right
    inner_height = source.height - removed.top - removed.bottom
    if removed.any():
        steps.append(Step("crop", f"crop={inner_width}:{inner_height}:{removed.left}:{removed.top}"))

    if not already_progressive and deinterlace.active:
        steps.append(Step("deinterlace", ffmpeg_filter(deinterlace, field_order)))

    depth, _, vertical_divisor = PIXEL_FORMATS[pix_fmt]
    source_depth, source_horizontal, source_vertical = PIXEL_FORMATS.get(source_pix_fmt, (8, 2, 1))
    working = source_pix_fmt
    if depth > source_depth:
        working = {(2, 1): "yuv422p10le", (2, 2): "yuv420p10le", (1, 1): "yuv444p10le"}[
            (source_horizontal, source_vertical)
        ]
        steps.append(Step("bit-depth", f"format={working}"))

    spatial = []
    if r.chroma_shift.any():
        spatial.append(Step("chroma-shift", r.chroma_shift.filter()))
    if r.denoise.any():
        spatial.append(Step("denoise", r.denoise.filter()))
    if r.sharpen.any():
        spatial.append(Step("sharpen", r.sharpen.filter()))
    if spatial and interlaced:
        # Work on each field as its own picture so the fields never blend.
        first, last = spatial[0].stage, spatial[-1].stage
        spatial = [Step(first, "il=l=d:c=d"), *spatial, Step(last, "il=l=i:c=i")]
    steps += spatial

    if r.levels.any():
        steps.append(Step("levels", r.levels.filter()))

    if r.mask.any():
        steps.append(
            Step(
                "borders",
                f"pad={inner_width + r.mask.left + r.mask.right}:"
                f"{inner_height + r.mask.top + r.mask.bottom}:{r.mask.left}:{r.mask.top}:black",
            )
        )
        if r.border == "mirror":
            steps.append(
                Step(
                    "borders",
                    f"fillborders=left={r.mask.left}:right={r.mask.right}:top={r.mask.top}:"
                    f"bottom={r.mask.bottom}:mode=mirror",
                )
            )

    if output_colour != source_colour:
        steps.append(Step("colour-conversion", conversion_filter(source_colour, output_colour)))

    framed_width = inner_width + r.mask.left + r.mask.right
    framed_height = inner_height + r.mask.top + r.mask.bottom
    resize = (output.width, output.height) != (framed_width, framed_height)
    if resize and interlaced and output.height != framed_height:
        raise ValueError("Interlaced video cannot be resized vertically; deinterlace it first.")
    subsamples_vertically = vertical_divisor > PIXEL_FORMATS.get(working, (8, 2, 1))[2]
    if resize or (interlaced and subsamples_vertically):
        options = [f"w={output.width}", f"h={output.height}", "flags=lanczos+accurate_rnd+full_chroma_int"]
        if interlaced:
            options.append("interl=1")  # Keep each field's chroma with its own field.
        steps.append(Step("resize" if resize else "pixel-format", "scale=" + ":".join(options)))
    if pix_fmt != working or resize:
        steps.append(Step("pixel-format", f"format={pix_fmt}"))

    sar = Fraction(output.sar)
    steps.append(Step("aspect", f"setsar={sar.numerator}/{sar.denominator}"))
    steps.append(Step("colour-tags", output_colour.tag_filter()))
    return steps


def chain_text(steps: list[Step]) -> str:
    return ",".join(step.filter for step in steps)
