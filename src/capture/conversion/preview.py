"""Preview commands: before, after and split-screen pictures, and audio A/B clips.

Previews read a few frames of the master and write raw pictures to standard
output; nothing is written to disk and the master is only read.  A handful of
frames before the chosen position are processed too, so temporal noise
reduction and deinterlacing have settled by the frame that is shown.
"""

from __future__ import annotations

from dataclasses import replace
from fractions import Fraction
from pathlib import Path

from capture.conversion.capabilities import Tools
from capture.conversion.colour import Geometry, output_geometry
from capture.conversion.command import SourceProbe
from capture.conversion.recipe import Recipe
from capture.restoration.audio import SAMPLE_RATE, AudioTiming, audio_chain
from capture.restoration.video import VideoRestoration, chain_text, video_chain

MODES = ("before", "after", "split")
WARM_UP_FRAMES = 6


def _display_size(geometry: Geometry, height: int) -> tuple[int, int]:
    width = 2 * round(Fraction(height) * geometry.dar / 2)
    return int(width), int(height)


def _chain(recipe: Recipe, probe: SourceProbe, restoration: VideoRestoration) -> tuple[str, Geometry]:
    source = Geometry(probe.width, probe.height, recipe.source.sar())
    crop = restoration.crop
    geometry = output_geometry(
        probe.width,
        probe.height,
        source.sar,
        crop=(crop.left, crop.right, crop.top, crop.bottom),
        square_pixels=recipe.video.square_pixels,
        scale_height=recipe.video.scale_height,
    )
    # QTGMC is far too slow for an interactive picture; its fallback stands in.
    deinterlace = recipe.deinterlace.resolved(False)
    if deinterlace.active and recipe.source.field_order == "unknown":
        deinterlace = replace(deinterlace, method="none")
    steps = video_chain(
        restoration,
        deinterlace,
        recipe.source.field_order,
        source=source,
        output=geometry,
        pix_fmt=recipe.video.pix_fmt if recipe.video.codec != "copy" else "yuv422p",
        source_colour=recipe.source.colour_tags(),
        output_colour=recipe.output_colour(),
        source_pix_fmt=probe.pix_fmt or "yuv422p",
    )
    return chain_text(steps), geometry


def picture_command(
    recipe: Recipe,
    source: Path | str,
    probe: SourceProbe,
    position: float,
    *,
    mode: str = "after",
    height: int = 432,
    tools: Tools | None = None,
) -> tuple[list[str], int, int]:
    """Command writing raw RGB frames to standard output, with the frame width and height.

    Show the *last* frame of the output (see :func:`last_frame`).  ``before``
    is the untouched master frame; ``after`` is the full recipe; ``split``
    puts the picture without restoration on the left and with it on the right,
    both cropped and deinterlaced the same way so only the restoration differs.
    """
    if mode not in MODES:
        raise ValueError(f"Unknown preview mode {mode!r}.")
    tools = tools or Tools.from_environment()
    lead = WARM_UP_FRAMES / float(probe.frame_rate)
    begin = max(0.0, min(position, max(0.0, probe.duration - 0.2)) - lead)
    length = min(position, lead) + 1.5 / float(probe.frame_rate)
    command = [tools.ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{begin:.6f}", "-t", f"{length:.6f}"]
    command += ["-i", str(source), "-an", "-sn", "-dn"]
    if mode == "before":
        width, height = _display_size(Geometry(probe.width, probe.height, recipe.source.sar()), height)
        command += ["-vf", f"scale={width}:{height}:flags=bicubic,setsar=1,format=rgb24"]
    else:
        processed, geometry = _chain(recipe, probe, recipe.video_restoration)
        width, height = _display_size(geometry, height)
        fit = f"scale={width}:{height}:flags=bicubic,setsar=1"
        if mode == "after":
            command += ["-vf", f"{processed},{fit},format=rgb24"]
        else:
            plain, _ = _chain(recipe, probe, replace(VideoRestoration(), crop=recipe.video_restoration.crop))
            half = width // 2
            graph = (
                f"[0:v]split[a][b];[a]{plain},{fit},crop={half}:{height}:0:0[l];"
                f"[b]{processed},{fit},crop={width - half}:{height}:{half}:0[r];"
                f"[l][r]hstack,drawbox=x={half - 1}:y=0:w=2:h={height}:color=white@0.7:t=fill,format=rgb24"
            )
            command += ["-filter_complex", graph]
    command += ["-fps_mode", "passthrough", "-f", "rawvideo", "-"]
    return command, width, height


def last_frame(data: bytes, width: int, height: int) -> bytes | None:
    """The final complete RGB frame in FFmpeg's output, or None if there is none."""
    size = width * height * 3
    count = len(data) // size
    return data[(count - 1) * size : count * size] if count else None


def audio_command(
    recipe: Recipe,
    source: Path | str,
    start: float,
    duration: float = 10.0,
    *,
    processed: bool = True,
    tools: Tools | None = None,
) -> list[str]:
    """Command writing a short WAV clip to standard output, original or processed.

    Timing correction is left out of the processed clip so the two versions
    line up for comparison.  Loudness normalisation without a stored
    measurement uses FFmpeg's one-pass mode here, which is close to but not
    identical to the final result.
    """
    tools = tools or Tools.from_environment()
    command = [tools.ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{max(0.0, start):.6f}"]
    command += ["-t", f"{duration:.6f}", "-i", str(source), "-vn", "-map", "0:a:0"]
    if processed:
        filters = audio_chain(replace(recipe.audio_restoration, timing=AudioTiming()))
        if filters:
            command += ["-af", ",".join(filters)]
    return command + ["-c:a", "pcm_s16le", "-ar", str(SAMPLE_RATE), "-ac", "2", "-f", "wav", "-"]
