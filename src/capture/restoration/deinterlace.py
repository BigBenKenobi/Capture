"""Deinterlacing choices: FFmpeg's built-in deinterlacers and optional QTGMC.

BWDIF stays the default.  Every method can run single-rate (one frame per
frame, 25p for PAL) or double-rate (one frame per field, 50p for PAL, which
keeps the full temporal resolution of the tape).

QTGMC runs through VapourSynth and is strictly optional: nothing in this module
imports VapourSynth, and :func:`qtgmc_status` reports plainly whether it can be
used so callers can fall back to an FFmpeg deinterlacer.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

FFMPEG_METHODS = ("bwdif", "yadif", "w3fdif", "estdif")
METHODS = ("none", *FFMPEG_METHODS, "qtgmc")
RATES = ("single", "double")
FIELD_ORDERS = ("tff", "bff")
QTGMC_PRESETS = (
    "Placebo",
    "Very Slow",
    "Slower",
    "Slow",
    "Medium",
    "Fast",
    "Faster",
    "Very Fast",
    "Super Fast",
    "Ultra Fast",
    "Draft",
)

METHOD_TITLES = {
    "none": "Off (keep interlaced)",
    "bwdif": "BWDIF (fast, recommended)",
    "yadif": "YADIF (fastest)",
    "w3fdif": "W3FDIF (BBC Weston three-field)",
    "estdif": "ESTDIF (edge slope tracing)",
    "qtgmc": "QTGMC (slow, best; needs VapourSynth)",
}


@dataclass(frozen=True)
class Deinterlace:
    method: str = "bwdif"
    rate: str = "double"
    qtgmc_preset: str = "Slower"
    # Used instead of QTGMC when VapourSynth or its plugins are missing.
    fallback: str = "bwdif"

    def problems(self) -> list[str]:
        issues = []
        if self.method not in METHODS:
            issues.append(f"Unknown deinterlacer {self.method!r}.")
        if self.rate not in RATES:
            issues.append(f"Unknown deinterlacing rate {self.rate!r}; use single or double.")
        if self.fallback not in FFMPEG_METHODS:
            issues.append(f"The QTGMC fallback must be one of {', '.join(FFMPEG_METHODS)}.")
        if self.qtgmc_preset not in QTGMC_PRESETS:
            issues.append(f"Unknown QTGMC preset {self.qtgmc_preset!r}.")
        return issues

    @property
    def active(self) -> bool:
        return self.method != "none"

    def frames_per_frame(self) -> int:
        return 2 if self.active and self.rate == "double" else 1

    def resolved(self, qtgmc_available: bool) -> Deinterlace:
        """The settings that will really run: QTGMC only when it is available."""
        if self.method == "qtgmc" and not qtgmc_available:
            return replace(self, method=self.fallback)
        return self


def ffmpeg_filter(settings: Deinterlace, field_order: str) -> str:
    """The FFmpeg filter for a built-in deinterlacer, honouring the given field order."""
    if settings.method not in FFMPEG_METHODS:
        raise ValueError(f"{settings.method!r} is not an FFmpeg deinterlacer.")
    if field_order not in FIELD_ORDERS:
        raise ValueError("Deinterlacing needs a known field order (tff or bff).")
    double = settings.rate == "double"
    if settings.method in ("bwdif", "yadif"):
        return f"{settings.method}=mode={'send_field' if double else 'send_frame'}:parity={field_order}:deint=all"
    mode = "field" if double else "frame"
    if settings.method == "w3fdif":
        return f"w3fdif=filter=complex:mode={mode}:parity={field_order}:deint=all"
    return f"estdif=mode={mode}:parity={field_order}:deint=all"


# ------------------------------------------------------------------ QTGMC

_OPEN_SOURCE = """
def _open(path):
    if hasattr(core, "bs"):
        return core.bs.VideoSource(source=path)
    if hasattr(core, "ffms2"):
        return core.ffms2.Source(source=path)
    if hasattr(core, "lsmas"):
        return core.lsmas.LWLibavSource(source=path)
    raise RuntimeError("No VapourSynth source plugin (BestSource, FFMS2 or L-SMASH) is installed.")
"""

_PROBE_SCRIPT = """import vapoursynth as vs
from vapoursynth import core
import havsfunc
if not (hasattr(core, "bs") or hasattr(core, "ffms2") or hasattr(core, "lsmas")):
    raise RuntimeError("No VapourSynth source plugin (BestSource, FFMS2 or L-SMASH) is installed.")
clip = core.std.BlankClip(width=720, height=576, format=vs.YUV422P8, length=4, fpsnum=25, fpsden=1)
havsfunc.QTGMC(clip, Preset="Draft", TFF=True).set_output()
"""


def qtgmc_script(
    source: Path | str,
    settings: Deinterlace,
    field_order: str,
    *,
    start_frame: int | None = None,
    end_frame: int | None = None,
) -> str:
    """A VapourSynth script that deinterlaces ``source`` with QTGMC.

    ``start_frame`` (inclusive) and ``end_frame`` (exclusive) select a section
    of the master in source frames.
    """
    if field_order not in FIELD_ORDERS:
        raise ValueError("QTGMC needs a known field order (tff or bff).")
    lines = [
        "import vapoursynth as vs",
        "from vapoursynth import core",
        "import havsfunc",
        _OPEN_SOURCE,
        f"clip = _open({str(source)!r})",
    ]
    if start_frame is not None or end_frame is not None:
        lines.append(f"clip = clip[{start_frame or 0}:{'' if end_frame is None else end_frame}]")
    divisor = 1 if settings.rate == "double" else 2
    lines += [
        f"clip = havsfunc.QTGMC(clip, Preset={settings.qtgmc_preset!r}, TFF={field_order == 'tff'}, "
        f"FPSDivisor={divisor})",
        "clip.set_output()",
        "",
    ]
    return "\n".join(lines)


def qtgmc_pipe_command(script: Path | str, vspipe: str = "vspipe") -> list[str]:
    """Command that writes the script's video to standard output as YUV4MPEG."""
    return [vspipe, "-c", "y4m", str(script), "-"]


@dataclass(frozen=True)
class OptionalDependency:
    name: str
    available: bool
    detail: str


def qtgmc_status(vspipe: str = "vspipe", timeout: float = 60.0) -> OptionalDependency:
    """Whether QTGMC can run here, with a plain explanation when it cannot."""
    executable = shutil.which(vspipe)
    if not executable:
        return OptionalDependency(
            "QTGMC",
            False,
            "VapourSynth (the vspipe command) is not installed. "
            "QTGMC is optional; the built-in deinterlacers work without it.",
        )
    with tempfile.TemporaryDirectory(prefix="capture-qtgmc-") as folder:
        script = Path(folder) / "probe.vpy"
        script.write_text(_PROBE_SCRIPT)
        try:
            result = subprocess.run(
                [executable, "--info", str(script), "-"], capture_output=True, text=True, timeout=timeout
            )
        except (OSError, subprocess.SubprocessError) as error:
            return OptionalDependency("QTGMC", False, f"VapourSynth could not be started: {error}")
    if result.returncode != 0:
        lines = (result.stderr or result.stdout).strip().splitlines()
        reason = lines[-1] if lines else f"vspipe exited with status {result.returncode}"
        return OptionalDependency(
            "QTGMC",
            False,
            f"VapourSynth is installed but QTGMC cannot run (havsfunc and its plugins are needed): {reason}",
        )
    return OptionalDependency("QTGMC", True, f"QTGMC is available through {executable}.")
