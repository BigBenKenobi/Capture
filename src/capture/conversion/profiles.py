"""Built-in export profiles: ready-made recipes for the common outputs.

A profile never decides anything about the tape itself.  Field order, display
shape and colour interpretation belong to the recording and are filled in with
:func:`recipe_for`; a profile left with an unknown field order refuses to
deinterlace rather than guess.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from capture.conversion.recipe import AudioOutput, Recipe, SourceInfo, VideoOutput
from capture.restoration.deinterlace import Deinterlace
from capture.restoration.video import Edges, VideoRestoration


@dataclass(frozen=True)
class Profile:
    id: str
    title: str
    description: str
    recipe: Recipe


# Head-switching noise sits in the last few lines of a VHS picture.  Viewing
# copies hide it behind a border so the frame keeps its standard size.
_VIEWING_PICTURE = VideoRestoration(mask=Edges(bottom=8))
_OFF = Deinterlace(method="none")
_DOUBLE = Deinterlace(method="bwdif", rate="double")
_SINGLE = Deinterlace(method="bwdif", rate="single")

_PROFILES = [
    Profile(
        "preservation-copy",
        "Preservation master copy",
        "An exact copy of the master's video and audio streams in a new Matroska file. Nothing is "
        "re-encoded or changed.",
        Recipe(
            category="preservation",
            deinterlace=_OFF,
            container="mkv",
            video=VideoOutput(codec="copy", quality=0, speed="", pix_fmt="yuv422p"),
            audio=AudioOutput(codec="copy"),
        ),
    ),
    Profile(
        "lossless-edit",
        "Lossless edited export",
        "A section of the master re-wrapped as FFV1 and PCM. Every exported frame and sample is "
        "identical to the master; interlacing, resolution and timing are untouched.",
        Recipe(
            category="preservation",
            deinterlace=_OFF,
            container="mkv",
            video=VideoOutput(codec="ffv1", quality=0, speed="", pix_fmt="yuv422p"),
            audio=AudioOutput(codec="pcm_s16le"),
        ),
    ),
    Profile(
        "restored-hq",
        "High-quality restored copy",
        "A lossless 10-bit intermediate (FFV1, 24-bit PCM) that carries deinterlacing and any "
        "restoration you set, for further editing or later re-encoding.",
        Recipe(
            category="restored",
            deinterlace=_DOUBLE,
            container="mkv",
            video=VideoOutput(codec="ffv1", quality=0, speed="", pix_fmt="yuv422p10le"),
            audio=AudioOutput(codec="pcm_s24le"),
        ),
    ),
    Profile(
        "viewing-h264",
        "High-quality H.264 viewing copy",
        "Plays almost anywhere. Deinterlaced to 50 frames a second so motion stays as smooth as the tape.",
        Recipe(
            category="viewing",
            deinterlace=_DOUBLE,
            video_restoration=_VIEWING_PICTURE,
            container="mp4",
            video=VideoOutput(codec="libx264", quality=17, speed="slow"),
            audio=AudioOutput(codec="aac", bitrate_kbps=192),
        ),
    ),
    Profile(
        "viewing-h265",
        "High-efficiency H.265 viewing copy",
        "About half the size of H.264 at the same quality; needs a reasonably modern player.",
        Recipe(
            category="viewing",
            deinterlace=_DOUBLE,
            video_restoration=_VIEWING_PICTURE,
            container="mp4",
            video=VideoOutput(codec="libx265", quality=20, speed="slow"),
            audio=AudioOutput(codec="aac", bitrate_kbps=192),
        ),
    ),
    Profile(
        "viewing-pal-50p",
        "PAL 50p viewing copy",
        "A quicker everyday H.264 copy at the PAL frame size and 50 progressive frames a second.",
        Recipe(
            category="viewing",
            deinterlace=_DOUBLE,
            video_restoration=_VIEWING_PICTURE,
            container="mp4",
            video=VideoOutput(codec="libx264", quality=19, speed="medium"),
            audio=AudioOutput(codec="aac", bitrate_kbps=192),
        ),
    ),
    Profile(
        "viewing-compatible",
        "Compatible 4:3 square-pixel copy",
        "768x576 square pixels at 25 frames a second for older players, phones and editing software "
        "that ignore pixel shape.",
        Recipe(
            category="viewing",
            deinterlace=_SINGLE,
            video_restoration=_VIEWING_PICTURE,
            container="mp4",
            video=VideoOutput(codec="libx264", quality=18, speed="medium", square_pixels=True, level="3.1"),
            audio=AudioOutput(codec="aac", bitrate_kbps=160),
        ),
    ),
    Profile(
        "custom",
        "Custom export settings",
        "Starts from the H.264 viewing copy; change anything.",
        Recipe(
            category="viewing",
            deinterlace=_DOUBLE,
            video_restoration=_VIEWING_PICTURE,
            container="mp4",
            video=VideoOutput(codec="libx264", quality=17, speed="slow"),
            audio=AudioOutput(codec="aac", bitrate_kbps=192),
        ),
    ),
]
PROFILES = {profile.id: replace(profile, recipe=replace(profile.recipe, profile=profile.id)) for profile in _PROFILES}
DEFAULT_PROFILE = "viewing-h264"


def recipe_for(profile_id: str, source: SourceInfo | None = None) -> Recipe:
    """The profile's recipe, applied to one recording's source description."""
    if profile_id not in PROFILES:
        raise KeyError(f"Unknown export profile {profile_id!r}.")
    recipe = PROFILES[profile_id].recipe
    return replace(recipe, source=source) if source is not None else recipe


def matching_profile(recipe: Recipe) -> str:
    """The built-in profile these settings equal (ignoring the source), else ``custom``."""
    for profile in PROFILES.values():
        if profile.id != "custom" and replace(profile.recipe, source=recipe.source, profile=recipe.profile) == recipe:
            return profile.id
    return "custom"
