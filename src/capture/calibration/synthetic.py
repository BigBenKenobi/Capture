"""Generated test material with known answers, so the calibration tools can be checked
without a tape or a capture device.

Passing a check on this material shows the *tools* work. It says nothing about a real
deck, tape or capture device; those need the hardware and VHS validation steps.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from . import media


def _run(command: list[str]) -> None:
    try:
        subprocess.run(command, check=True, capture_output=True, stdin=subprocess.DEVNULL)
    except FileNotFoundError as error:
        raise media.MediaError("ffmpeg was not found.") from error
    except subprocess.CalledProcessError as error:
        raise media.MediaError(
            "FFmpeg could not generate the test clip: " + error.stderr.decode(errors="replace").strip()[-500:]
        ) from error


def interlaced_clip(
    path, order: str = "tff", seconds: float = 6.0, size: tuple[int, int] = (720, 576), frame_rate: int = 25
) -> Path:
    """A clip with steady motion in a known field order.

    ``order``: ``tff`` or ``bff`` for true interlaced motion, ``progressive`` for motion
    where both fields show the same instant, ``static`` for no motion at all.
    The file is new; an existing file is never replaced.
    """
    path = Path(path)
    width, height = size
    box_width, box_height, span = width // 8, height // 5, width - width // 8

    def moving(rate):
        # Overlays, not drawbox: overlay positions are evaluated for every frame on every FFmpeg.
        return (
            f"testsrc2=s={width}x{height}:r={rate}[capture_bg];"
            f"color=c=white:s={box_width}x{box_height}:r={rate}[capture_w];"
            f"color=c=black:s={box_width}x{box_height}:r={rate}[capture_k];"
            f"[capture_bg][capture_w]overlay=x='mod(t*{width},{span})':y={height // 6}:shortest=1[capture_1];"
            f"[capture_1][capture_k]overlay=x='{span}-mod(t*{width // 2},{span})':y={height // 2}:shortest=1"
        )

    if order in ("tff", "bff"):
        source = (
            f"{moving(frame_rate * 2)},tinterlace=mode={'interleave_top' if order == 'tff' else 'interleave_bottom'}"
        )
    elif order == "progressive":
        source = moving(frame_rate)
    elif order == "static":
        source = f"color=c=gray:s={width}x{height}:r={frame_rate},drawbox=x=40:y=40:w=80:h=80:color=white:t=fill"
    else:
        raise ValueError("order must be tff, bff, progressive or static")
    _run(
        [
            media.FFMPEG,
            "-v",
            "error",
            "-nostdin",
            "-n",
            "-f",
            "lavfi",
            "-i",
            source,
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo",
            "-t",
            f"{seconds}",
            "-pix_fmt",
            "yuv422p",
            "-c:v",
            "ffv1",
            "-level",
            "3",
            "-c:a",
            "pcm_s16le",
            str(path),
        ]
    )
    return path


def flash_click_clip(
    path,
    seconds: float = 20.0,
    interval: float = 2.0,
    offset_ms: float = 0.0,
    drift_ppm: float = 0.0,
    jump_ms: float = 0.0,
    jump_at: float | None = None,
    noise: float = 0.0,
    size: tuple[int, int] = (720, 576),
    frame_rate: int = 25,
    first_flash: float = 1.0,
) -> Path:
    """Flash-and-click calibration clip: a one-frame white flash with a 2 ms click.

    The click is placed ``offset_ms`` after its flash (negative: before), slides by
    ``drift_ppm``, and steps by ``jump_ms`` from ``jump_at`` seconds. Playing this clip from
    a camcorder or player into the capture chain measures the chain; analysing the file
    directly checks the analysis.
    """
    path = Path(path)
    width, height = size
    every = round(interval * frame_rate)
    first = round(first_flash * frame_rate)
    video = (
        f"color=c=0x101010:s={width}x{height}:r={frame_rate},"
        f"drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='eq(mod(n-{first},{every}),0)*gte(n,{first})'"
    )
    shift = f"({offset_ms / 1000.0}+{jump_ms / 1000.0}*gte(t,{jump_at if jump_at is not None else 1e12}))"
    rate = 1 + drift_ppm / 1e6
    # u is the flash-timeline position of audio time t; a click sounds for 2 ms after each flash.
    position = f"((t-{shift})/{rate}-{first_flash})"
    click = f"0.8*gte({position},0)*lt(mod({position},{every / frame_rate}),0.002)"
    hiss = f"+{noise}*(random(0)*2-1)" if noise else ""
    audio = f"aevalsrc=exprs='{click}{hiss}|{click}{hiss}':s=48000"
    _run(
        [
            media.FFMPEG,
            "-v",
            "error",
            "-nostdin",
            "-n",
            "-f",
            "lavfi",
            "-i",
            video,
            "-f",
            "lavfi",
            "-i",
            audio,
            "-t",
            f"{seconds}",
            "-pix_fmt",
            "yuv422p",
            "-c:v",
            "ffv1",
            "-level",
            "3",
            "-c:a",
            "pcm_s16le",
            str(path),
        ]
    )
    return path


def blank_sections_clip(
    path, sections: list[tuple[str, float]], size: tuple[int, int] = (720, 576), frame_rate: int = 25
) -> Path:
    """Programme, black and blue-screen stretches in a given order.

    ``sections`` is a list of ``(kind, seconds)`` with kind ``programme``, ``black``,
    ``blue`` or ``dark`` (a dim but real picture, which must not count as blank).
    Programme has a tone; black and blue are silent.
    """
    path = Path(path)
    width, height = size
    inputs, labels = [], []
    sources = {
        "programme": f"testsrc2=s={width}x{height}:r={frame_rate}",
        "black": f"color=c=black:s={width}x{height}:r={frame_rate}",
        "blue": f"color=c=0x0000d0:s={width}x{height}:r={frame_rate}",
        "dark": f"testsrc2=s={width}x{height}:r={frame_rate},eq=brightness=-0.35:contrast=0.5",
    }
    for index, (kind, length) in enumerate(sections):
        if kind not in sources:
            raise ValueError(f"Unknown section kind: {kind}")
        tone = "sine=f=440:r=48000" if kind in ("programme", "dark") else "anullsrc=r=48000:cl=stereo"
        inputs += ["-f", "lavfi", "-t", f"{length}", "-i", sources[kind], "-f", "lavfi", "-t", f"{length}", "-i", tone]
        labels.append(
            f"[{2 * index}:v]format=yuv422p[v{index}];"
            f"[{2 * index + 1}:a]aformat=sample_fmts=s16:channel_layouts=stereo,volume=0.3[a{index}];"
        )
    joined = "".join(labels) + "".join(f"[v{i}][a{i}]" for i in range(len(sections)))
    joined += f"concat=n={len(sections)}:v=1:a=1[v][a]"
    _run(
        [
            media.FFMPEG,
            "-v",
            "error",
            "-nostdin",
            "-n",
            *inputs,
            "-filter_complex",
            joined,
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-pix_fmt",
            "yuv422p",
            "-c:v",
            "ffv1",
            "-level",
            "3",
            "-c:a",
            "pcm_s16le",
            str(path),
        ]
    )
    return path
