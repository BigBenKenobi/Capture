"""Lossless, frame-accurate export of programmes from a preservation master.

The master is opened read-only and decoded; the chosen frames are written to
a new FFV1 + PCM Matroska file in the session's ``derivatives/`` folder.  The
export keeps the master's picture size, pixel format, interlacing, aspect
ratio and each frame's and sample's own timing.  It never overwrites
anything: an existing output name is refused.

Every export is then checked against the master:

* each exported frame must hash (SHA-256 of the decoded picture) the same as
  the corresponding master frame, read back by an independent seek;
* the exported audio must be byte-for-byte the master's samples for the same
  span, sliced out of the master independently by sample number;
* picture and sound must start together exactly as they did in the master;
* the output must decode from end to end without error;
* the master's size and modification time must be unchanged.

Only a verified export is given its final name.  A sidecar
``<name>.export.json`` records what was done so it can be repeated.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from capture.editing.edl import EditError, Programme, load_edits, normalise_ranges
from capture.editing.frames import MICRO, FrameIndex, MasterError, MasterInfo, load_frame_index, probe_master
from capture.library._io import atomic_write_json, read_json
from capture.library.layout import SessionPaths, is_master

EXPORT_SCHEMA = "capture.export"
EXPORT_SCHEMA_VERSION = 1
SEEK_MARGIN_US = 2 * MICRO
VERIFY_MARGIN_US = 5 * MICRO
_RAW_AUDIO = {"pcm_s16le": "s16le", "pcm_s24le": "s24le", "pcm_s32le": "s32le"}
_FIELD_ORDERS = {"tt", "bb", "tb", "bt", "progressive"}


class ExportError(RuntimeError):
    """An export that did not happen or did not verify; the message is for the person exporting."""


class ExportCancelled(ExportError):
    pass


@dataclass
class ExportResult:
    name: str
    output: Path | None = None
    ok: bool = False
    cancelled: bool = False
    frames: int = 0
    audio_bytes: int = 0
    checks: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    sidecar: Path | None = None
    log: Path | None = None


def _seconds(microseconds: int) -> str:
    sign = "-" if microseconds < 0 else ""
    whole, part = divmod(abs(microseconds), MICRO)
    return f"{sign}{whole}.{part:06d}"


def _escape_metadata(text: str) -> str:
    for character in ("\\", "=", ";", "#"):
        text = text.replace(character, "\\" + character)
    return text.replace("\n", "\\\n")


def _first_field(field_order: str) -> str:
    """Which field is shown first.  FFmpeg versions differ in whether they label interleaved
    top-first video "tt" or "tb" (and "bb" or "bt"); the display order is what must not change."""
    return {"tt": "top", "tb": "top", "bb": "bottom", "bt": "bottom"}.get(field_order, field_order)


def _audio_codec(info: MasterInfo) -> str:
    return info.audio_codec if info.audio_codec in _RAW_AUDIO else "pcm_s16le"


@dataclass(frozen=True)
class _Span:
    """One range of a programme with its real times on the master's clock (microseconds)."""

    first: int
    end: int
    start_us: int  # time of the first frame kept: where sound is cut and what becomes time zero
    end_us: int  # time of the first frame not kept
    picture_from_us: int  # safely between frames: where the picture is cut
    picture_to_us: int
    offset_us: int  # where this span starts in the exported programme
    first_sample: int = 0  # sound is cut by sample number: first sample kept ...
    end_sample: int = 0  # ... and first sample not kept

    @property
    def frames(self) -> int:
        return self.end - self.first


def plan_spans(programme: Programme, index: FrameIndex) -> list[_Span]:
    ranges = normalise_ranges(programme.ranges, index.count)
    if not ranges:
        raise ExportError(f"{programme.name}: nothing is selected, so there is nothing to export.")
    spans = []
    offset = 0
    for first, end in ranges:
        start_us, end_us = index.time_of(first), index.time_of(end)
        spans.append(
            _Span(
                first,
                end,
                start_us,
                end_us,
                index.cut_before(first),
                index.cut_before(end),
                offset,
                index.sample_at(start_us),
                # Sound that runs a little past the last picture of the tape is kept, not trimmed.
                index.total_samples if end == index.count else index.sample_at(end_us),
            )
        )
        offset += end_us - start_us
    return spans


def chapters_file(programme: Programme, spans: list[_Span], index: FrameIndex) -> str | None:
    """FFmpeg metadata text for the programme's chapters, timed in the exported file."""
    total = spans[-1].offset_us + spans[-1].end_us - spans[-1].start_us
    starts = []
    for chapter in programme.chapters:
        for span in spans:
            if span.first <= chapter.frame < span.end:
                starts.append((span.offset_us + index.time_of(chapter.frame) - span.start_us, chapter.title))
    if not starts:
        return None
    starts.sort()
    lines = [";FFMETADATA1"]
    for position, (start, title) in enumerate(starts):
        end = starts[position + 1][0] if position + 1 < len(starts) else total
        lines += ["[CHAPTER]", "TIMEBASE=1/1000000", f"START={start}", f"END={max(end, start + 1)}",
                  f"title={_escape_metadata(title or f'Chapter {position + 1}')}"]  # fmt: skip
    return "\n".join(lines) + "\n"


def audio_landing(
    info: MasterInfo, index: FrameIndex, span: _Span, margin_us: int = SEEK_MARGIN_US, ffmpeg: str = "ffmpeg"
) -> tuple[int, int]:
    """Where decoding of the sound for ``span`` will start.

    Returns ``(seek, samples_before)``: the ``-ss`` value in microseconds (0 = read from the
    start) and how many samples of the master come before the first packet FFmpeg then delivers.
    Knowing that packet lets the cut be made by counting samples, which is exact.
    """
    seek = index.time_of_sample(span.first_sample) - margin_us - info.start_us
    if seek <= 0:
        return 0, 0
    command = [ffmpeg, "-v", "error", "-nostdin", "-copyts", "-ss", _seconds(seek), "-noaccurate_seek",
               "-i", str(info.path), "-map", "0:a:0", "-vn", "-c:a", _audio_codec(info), "-frames:a", "1",
               "-f", "framecrc", "-"]  # fmt: skip
    process = subprocess.run(command, capture_output=True, text=True, check=False)
    base = None
    for line in process.stdout.splitlines():
        if line.startswith("#tb 0:"):
            base = Fraction(line.split(":", 1)[1].strip())
        elif line and not line.startswith("#") and base is not None:
            pts_us = round(int(line.split(",")[2]) * base * MICRO)
            before = index.samples_before[index.packet_with_pts(pts_us)]
            if before > span.first_sample:
                break
            return seek, before
    raise ExportError(f"Could not find where the sound starts for this cut. {process.stderr.strip()[-300:]}")


def build_export_command(
    info: MasterInfo,
    spans: list[_Span],
    output: Path,
    landings: list[tuple[int, int]] | None = None,
    tags: dict[str, str] | None = None,
    chapters: Path | None = None,
    ffmpeg: str = "ffmpeg",
) -> list[str]:
    """The FFmpeg command for one programme.  Pure: nothing is run or written here.

    ``landings`` holds ``audio_landing()`` for each span (required when the master has sound).
    """
    if is_master(output) or output.resolve() == info.path.resolve():
        raise ExportError("An export can never be written over a master.")
    if info.has_audio and (landings is None or len(landings) != len(spans)):
        raise ExportError("The sound cut points were not worked out.")
    command = [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info", "-n", "-xerror", "-copyts"]
    for span in spans:
        # A coarse seek for speed only; the exact cut is made by the filters below on real
        # timestamps.  FFmpeg counts -ss from the container's start time, so that is subtracted.
        seek = span.picture_from_us - SEEK_MARGIN_US - info.start_us
        if seek > 0:
            command += ["-ss", _seconds(seek)]
        command += ["-err_detect", "crccheck+explode", "-an", "-i", str(info.path)]
    for seek, _ in landings or [] if info.has_audio else []:
        if seek > 0:
            command += ["-ss", _seconds(seek), "-noaccurate_seek"]
        command += ["-err_detect", "crccheck+explode", "-vn", "-i", str(info.path)]
    inputs = len(spans) * (2 if info.has_audio else 1)
    if chapters is not None:
        command += ["-f", "ffmetadata", "-i", str(chapters)]
    graph = []
    for number, span in enumerate(spans):
        graph.append(
            f"[{number}:v:0]trim=start={_seconds(span.picture_from_us)}:end={_seconds(span.picture_to_us)},"
            f"setpts=PTS-({_seconds(span.start_us)})/TB[v{number}]"
        )
        if info.has_audio and landings:
            landed = landings[number][1]
            zero = round(span.start_us * info.sample_rate / MICRO)
            # Cut by sample count from the packet decoding starts at; keep each sample's own time.
            graph.append(
                f"[{len(spans) + number}:a:0]atrim=start_sample={span.first_sample - landed}:"
                f"end_sample={span.end_sample - landed},asetpts=max(PTS-({zero})\\,0)[a{number}]"
            )
    if len(spans) > 1:
        # Picture and sound are joined separately.  A combined concat would pad the sound with
        # silence to match the picture's length at each join, which would alter the recording.
        graph.append("".join(f"[v{n}]" for n in range(len(spans))) + f"concat=n={len(spans)}:v=1:a=0[v]")
        if info.has_audio:
            graph.append("".join(f"[a{n}]" for n in range(len(spans))) + f"concat=n={len(spans)}:v=0:a=1[a]")
        video, audio = "[v]", "[a]"
    else:
        video, audio = "[v0]", "[a0]"
    command += ["-filter_complex", ";".join(graph), "-map", video]
    if info.has_audio:
        command += ["-map", audio]
    command += [
        "-map_metadata:g",
        "-1",
        "-map_metadata:s",
        "-1",
        "-map_chapters",
        str(inputs) if chapters is not None else "-1",
    ]
    command += ["-c:v", "ffv1", "-level", "3", "-g", "1", "-slicecrc", "1", "-fps_mode", "passthrough",
                "-enc_time_base:v", "1:1000000"]  # fmt: skip
    if info.pix_fmt:
        command += ["-pix_fmt", info.pix_fmt]
    if info.field_order in _FIELD_ORDERS:
        command += ["-field_order", info.field_order]
    for key, value in info.colour:
        option = {"color_range": "-color_range", "color_space": "-colorspace", "color_transfer": "-color_trc",
                  "color_primaries": "-color_primaries"}[key]  # fmt: skip
        command += [option, value]
    if info.has_audio:
        command += ["-c:a", _audio_codec(info)]
    for key, value in (tags or {}).items():
        if value:
            command += ["-metadata", f"{key}={value}"]
    command += ["-avoid_negative_ts", "disabled", "-progress", "pipe:1", "-f", "matroska", str(output)]
    return command


# ---------------------------------------------------------------- verification
def _frame_hashes(command: list[str]) -> list[str]:
    """Run an FFmpeg framehash command and return the per-frame SHA-256 column."""
    process = subprocess.run(command, capture_output=True, text=True, check=False)
    if process.returncode:
        raise ExportError(f"Decoding failed during verification: {process.stderr.strip()[-600:]}")
    hashes = []
    for line in process.stdout.splitlines():
        if line and not line.startswith("#"):
            hashes.append(line.rsplit(",", 1)[-1].strip())
    return hashes


def _master_audio_digest(info: MasterInfo, index: FrameIndex, spans: list[_Span], ffmpeg: str) -> tuple[str, int]:
    """SHA-256 and byte count of the spans' sound, sliced out of the master's raw audio here in
    Python (not by FFmpeg's filters), starting from a different seek point than the export used."""
    digest = hashlib.sha256()
    total = 0
    block = info.block_bytes
    for span in spans:
        seek, before = audio_landing(info, index, span, VERIFY_MARGIN_US, ffmpeg)
        command = [ffmpeg, "-v", "error", "-nostdin", "-xerror", "-err_detect", "crccheck+explode"]
        if seek > 0:
            command += ["-ss", _seconds(seek), "-noaccurate_seek"]
        codec = _audio_codec(info)
        command += ["-i", str(info.path), "-map", "0:a:0", "-vn", "-c:a", codec, "-f", _RAW_AUDIO[codec], "-"]
        skip = (span.first_sample - before) * block
        want = (span.end_sample - span.first_sample) * block
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            assert process.stdout is not None
            while skip > 0 and (chunk := process.stdout.read(min(skip, 1 << 20))):
                skip -= len(chunk)
            while want > 0 and (chunk := process.stdout.read(min(want, 1 << 20))):
                digest.update(chunk)
                total += len(chunk)
                want -= len(chunk)
            process.kill()
    return digest.hexdigest(), total


def _file_audio_digest(path: Path, info: MasterInfo, ffmpeg: str) -> tuple[str, int]:
    codec = _audio_codec(info)
    command = [ffmpeg, "-v", "error", "-nostdin", "-xerror", "-err_detect", "crccheck+explode", "-i", str(path),
               "-map", "0:a:0", "-vn", "-c:a", codec, "-f", _RAW_AUDIO[codec], "-"]  # fmt: skip
    digest = hashlib.sha256()
    total = 0
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        assert process.stdout is not None
        while chunk := process.stdout.read(1 << 20):
            digest.update(chunk)
            total += len(chunk)
        error = process.stderr.read().decode(errors="replace") if process.stderr else ""
    if process.returncode:
        raise ExportError(f"Decoding audio failed during verification: {error.strip()[-600:]}")
    return digest.hexdigest(), total


def verify_export(
    info: MasterInfo, index: FrameIndex, spans: list[_Span], output: Path, ffmpeg: str = "ffmpeg"
) -> dict[str, Any]:
    """Compare an exported file with the master.  Returns the checks; ``checks["ok"]`` is the verdict."""
    base = [ffmpeg, "-v", "error", "-nostdin", "-xerror", "-err_detect", "crccheck+explode"]
    hash_out = ["-map", "0:v:0", "-an", "-fps_mode", "passthrough", "-f", "framehash", "-hash", "sha256", "-"]
    checks: dict[str, Any] = {}
    errors: list[str] = []

    expected: list[str] = []
    for span in spans:
        # Independent of the export's filters: seek straight to the frame (every FFV1 frame is a
        # key frame) and take the next frames.  -ss counts from the container's start time.
        position = span.picture_from_us - info.start_us
        seek = ["-ss", _seconds(position)] if position > 0 else []
        expected += _frame_hashes([*base, *seek, "-i", str(info.path), "-frames:v", str(span.frames), *hash_out])
    actual = _frame_hashes([*base, "-i", str(output), *hash_out])
    wanted = sum(span.frames for span in spans)
    checks["video_frames_expected"] = wanted
    checks["video_frames_exported"] = len(actual)
    checks["video_frames_match"] = actual == expected and len(actual) == wanted
    if not checks["video_frames_match"]:
        different = next((n for n, pair in enumerate(zip(actual, expected, strict=False)) if pair[0] != pair[1]), None)
        errors.append(
            f"The exported picture does not match the master ({len(actual)} frames exported, {wanted} expected"
            + (f", first difference at exported frame {different}" if different is not None else "")
            + ")."
        )

    exported = probe_master(output)
    if info.has_audio:
        master_digest, master_bytes = _master_audio_digest(info, index, spans, ffmpeg)
        export_digest, export_bytes = _file_audio_digest(output, info, ffmpeg)
        wanted_bytes = sum(span.end_sample - span.first_sample for span in spans) * info.block_bytes
        checks["audio_bytes_expected"] = master_bytes
        checks["audio_bytes_exported"] = export_bytes
        checks["audio_sha256"] = export_digest
        checks["audio_matches"] = master_digest == export_digest and master_bytes == export_bytes == wanted_bytes
        if not checks["audio_matches"]:
            errors.append("The exported sound is not identical to the master's sound for the same span.")
        # Sound must start where it did in the master, relative to the first exported frame.
        lead = max(index.time_of_sample(spans[0].first_sample) - spans[0].start_us, 0)
        measured = (exported.audio_start_us or 0) - exported.video_start_us
        checks["audio_offset_expected_us"] = lead
        checks["audio_offset_measured_us"] = measured
        checks["audio_aligned"] = exported.has_audio and abs(measured - lead) <= 1500  # Matroska stores milliseconds
        if not checks["audio_aligned"]:
            errors.append(f"Sound and picture are {abs(measured - lead) / 1000:.1f} ms apart compared with the master.")
    same = {
        "width": exported.width == info.width,
        "height": exported.height == info.height,
        "pixel_format": exported.pix_fmt == info.pix_fmt,
        "field_order": _first_field(exported.field_order) == _first_field(info.field_order)
        or info.field_order == "unknown",
        "sample_aspect_ratio": exported.sample_aspect_ratio == info.sample_aspect_ratio or not info.sample_aspect_ratio,
        "sample_rate": exported.sample_rate == info.sample_rate,
        "channels": exported.channels == info.channels,
    }
    checks["format_preserved"] = same
    errors += [
        f"The export's {key.replace('_', ' ')} differs from the master's." for key, good in same.items() if not good
    ]
    checks["errors"] = errors
    checks["ok"] = not errors
    return checks


# --------------------------------------------------------------------- export
def _tags(session_root: Path, programme: Programme) -> dict[str, str]:
    tags: dict[str, str] = {}
    try:
        from capture.metadata.tape import export_tags, load_tape

        tags.update(export_tags(load_tape(session_root)))
        stored = read_json(SessionPaths(session_root).tape, {})
        if not (isinstance(stored, dict) and stored.get("tape_id")):
            tags.pop("source_tape_id", None)  # never embed an identity that is not saved with the tape
    except Exception as error:  # damaged tape metadata must not stop an export
        logging.getLogger("capture.editing").warning("Tape details were not embedded: %s", error)
    if programme.title:
        tags["title"] = programme.title
    tags.update(dict(programme.metadata))
    return tags


def _publish(partial: Path, final: Path) -> None:
    """Give a finished file its final name without ever replacing an existing file."""
    try:
        os.link(partial, final)  # fails if final exists, atomically
        partial.unlink()
    except FileExistsError as error:
        raise ExportError(f"{final.name} already exists; nothing was overwritten.") from error
    except OSError:
        if final.exists():
            raise ExportError(f"{final.name} already exists; nothing was overwritten.") from None
        partial.rename(final)


def export_programme(
    session_root: Path | str,
    programme: Programme | str,
    *,
    output_name: str | None = None,
    info: MasterInfo | None = None,
    index: FrameIndex | None = None,
    progress: Callable[[float], None] | None = None,
    cancel=None,
    ffmpeg: str = "ffmpeg",
) -> ExportResult:
    """Export one programme losslessly and verify it.  Never raises for an ordinary failure:
    the result says what went wrong.  ``cancel`` is a ``threading.Event``."""
    session_root = Path(session_root)
    paths = SessionPaths(session_root)
    name = programme if isinstance(programme, str) else programme.name
    result = ExportResult(name=name)
    partial: Path | None = None
    scratch: Path | None = None
    try:
        if isinstance(programme, str):
            programme = load_edits(session_root).document.programme(programme)
        stem = output_name or programme.name
        if not stem or Path(stem).name != stem or stem.startswith("."):
            raise ExportError(f"{stem!r} cannot be used as a file name.")
        final = paths.derivatives_dir / f"{stem}.mkv"
        if final.exists() or is_master(final):
            raise ExportError(
                f"{final.name} already exists in derivatives; choose another name. Nothing was overwritten."
            )
        info = info or probe_master(paths.master)
        index = index or load_frame_index(session_root, info)
        spans = plan_spans(programme, index)
        paths.derivatives_dir.mkdir(parents=True, exist_ok=True)
        partial = paths.derivatives_dir / f".{stem}.partial.mkv"
        partial.unlink(missing_ok=True)
        result.log = paths.derivatives_dir / f"{stem}.export.log"
        scratch = Path(tempfile.mkdtemp(prefix="capture-export-"))
        chapter_text = chapters_file(programme, spans, index)
        chapter_path = None
        if chapter_text:
            chapter_path = scratch / "chapters.txt"
            chapter_path.write_text(chapter_text, encoding="utf-8")
        landings = [audio_landing(info, index, span, ffmpeg=ffmpeg) for span in spans] if info.has_audio else None
        command = build_export_command(
            info, spans, partial, landings, _tags(session_root, programme), chapter_path, ffmpeg
        )
        run = ["nice", "-n", "10", *command] if shutil.which("nice") else command
        total_us = spans[-1].offset_us + spans[-1].end_us - spans[-1].start_us
        with result.log.open("wb") as log:
            log.write((" ".join(command) + "\n\n").encode())
            log.flush()
            with subprocess.Popen(run, stdout=subprocess.PIPE, stderr=log, text=True) as process:
                assert process.stdout is not None
                for line in process.stdout:
                    if cancel is not None and cancel.is_set():
                        process.terminate()
                        raise ExportCancelled("Export cancelled.")
                    if progress and line.startswith("out_time_us=") and line[12:].strip().lstrip("-").isdigit():
                        progress(min(max(int(line[12:]) / max(total_us, 1), 0.0), 0.99))
            if process.returncode:
                tail = result.log.read_text(errors="replace").strip().splitlines()[-3:]
                raise ExportError("FFmpeg could not export this programme: " + " ".join(tail))
        if cancel is not None and cancel.is_set():
            raise ExportCancelled("Export cancelled.")
        checks = verify_export(info, index, spans, partial, ffmpeg)
        status = paths.master.stat()
        checks["master_unchanged"] = (status.st_size, status.st_mtime_ns) == info.stat_key()
        if not checks["master_unchanged"]:
            checks["errors"].append("The master changed while exporting. Check the master before trusting anything.")
            checks["ok"] = False
        result.checks = checks
        result.frames = checks.get("video_frames_exported", 0)
        result.audio_bytes = checks.get("audio_bytes_exported", 0)
        if not checks["ok"]:
            raise ExportError("The export was not kept because it failed verification: " + " ".join(checks["errors"]))
        _publish(partial, final)
        partial = None
        result.output = final
        result.sidecar = paths.derivatives_dir / f"{stem}.export.json"
        atomic_write_json(
            result.sidecar,
            {
                "schema": EXPORT_SCHEMA,
                "schema_version": EXPORT_SCHEMA_VERSION,
                "kind": "lossless-edit",
                "created": datetime.now(UTC).isoformat(timespec="seconds"),
                "programme": programme.to_dict(str(info.frame_rate), index.count),
                "output": final.name,
                "output_bytes": final.stat().st_size,
                "master": {"name": paths.master.name, "bytes": info.size, "mtime_ns": info.mtime_ns},
                "frame_times": index.source,
                "spans": [
                    {
                        "in": s.first,
                        "out": s.end,
                        "start_us": s.start_us,
                        "end_us": s.end_us,
                        "first_sample": s.first_sample,
                        "end_sample": s.end_sample,
                    }
                    for s in spans
                ],
                "command": command,
                "checks": checks,
            },
        )
        result.ok = True
        if progress:
            progress(1.0)
    except ExportCancelled as error:
        result.cancelled = True
        result.errors.append(str(error))
    except (ExportError, EditError, MasterError, OSError) as error:
        result.errors.append(str(error))
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
    return result


def export_batch(
    session_root: Path | str,
    names: list[str] | None = None,
    *,
    progress: Callable[[str, float], None] | None = None,
    cancel=None,
    ffmpeg: str = "ffmpeg",
) -> list[ExportResult]:
    """Export several programmes (default: all of them), one after another.  A failure of one
    does not stop the rest."""
    session_root = Path(session_root)
    document = load_edits(session_root).document
    wanted = names if names is not None else document.names()
    results: list[ExportResult] = []
    info = index = None
    for name in wanted:
        if cancel is not None and cancel.is_set():
            results.append(ExportResult(name=name, cancelled=True, errors=["Export cancelled."]))
            continue
        try:
            programme = document.programme(name)
            info = info or probe_master(SessionPaths(session_root).master)
            index = index or load_frame_index(session_root, info)
        except (EditError, MasterError) as error:
            results.append(ExportResult(name=name, errors=[str(error)]))
            continue
        callback = (lambda fraction, name=name: progress(name, fraction)) if progress else None
        results.append(
            export_programme(
                session_root, programme, info=info, index=index, progress=callback, cancel=cancel, ffmpeg=ffmpeg
            )
        )
    return results
