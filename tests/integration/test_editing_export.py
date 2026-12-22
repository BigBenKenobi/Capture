"""Lossless cutting, checked against ground truth that does not use the exporter's method.

The ground truth decodes the *whole* synthetic master with no seeking and no
trimming, then slices frames and samples in Python.  The exporter must
reproduce exactly those frames and samples, and must leave the master
byte-for-byte unchanged.

Verified here: CLOUD (synthetic FFV1 + PCM masters).  Cutting real USB-Live2
captures and real VHS material remains to be verified on the workstation.
"""

import hashlib
import json
import shutil
import subprocess
import threading

import pytest

from capture.editing.editor import Editor
from capture.editing.export import (
    audio_landing,
    build_export_command,
    export_batch,
    export_programme,
    plan_spans,
    verify_export,
)
from capture.editing.frames import load_frame_index, probe_master
from capture.editing.waveform import build_waveform, load_waveform

pytestmark = [
    pytest.mark.ffmpeg,
    pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg and ffprobe"),
]

FRAMES = 100
RATE = 48000
BLOCK = 4  # bytes per stereo 16-bit sample


def make_master(root, video_pts="N*40000", audio_shift=0):
    """A small PAL-shaped master: 720x576 interlaced 4:2:2 FFV1 with 48 kHz stereo PCM."""
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            *("ffmpeg", "-v", "error", "-y", "-copyts", "-f", "lavfi", "-i"),
            f"testsrc2=size=720x576:rate=25:duration=4,format=yuv422p,setsar=16/15,setfield=tff,"
            f"settb=1/1000000,setpts={video_pts}",
            *("-f", "lavfi", "-i"),
            f"anoisesrc=color=pink:seed=7:sample_rate={RATE}:duration=4,aformat=channel_layouts=stereo,"
            f"asetpts=PTS+{audio_shift}",
            *("-c:v", "ffv1", "-level", "3", "-slicecrc", "1", "-flags", "+ilme+ildct", "-field_order", "tt"),
            *("-fps_mode", "passthrough", "-enc_time_base:v", "1:1000000", "-c:a", "pcm_s16le"),
            *("-avoid_negative_ts", "disabled", "-cluster_time_limit", "100", str(root / "master.mkv")),
        ],
        check=True,
    )
    return root


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def frame_hashes(path):
    """Per-frame SHA-256 of the fully decoded picture: no seeking, no filters."""
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0", "-fps_mode", "passthrough", "-f", "framehash",
         "-hash", "sha256", "-"],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    return [line.rsplit(",", 1)[-1].strip() for line in out.splitlines() if line and not line.startswith("#")]


def raw_audio(path):
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-f", "s16le", "-"], capture_output=True, check=True
    ).stdout


@pytest.fixture(scope="module")
def clean(tmp_path_factory):
    """Perfect timing: frame n is at n/25 s and audio starts at zero."""
    root = make_master(tmp_path_factory.mktemp("library") / "Tape-001")
    return root, sha256(root / "master.mkv"), frame_hashes(root / "master.mkv"), raw_audio(root / "master.mkv")


@pytest.fixture(scope="module")
def real(tmp_path_factory):
    """Like a real capture: starts at 0.137 s, runs 0.05 % slow, audio begins 13 ms after the picture."""
    root = make_master(tmp_path_factory.mktemp("library") / "Tape-002", "N*40020+137000", audio_shift=7200)
    return root, sha256(root / "master.mkv"), frame_hashes(root / "master.mkv"), raw_audio(root / "master.mkv")


def test_single_programme_is_frame_and_sample_exact(clean):
    root, digest, hashes, audio = clean
    edit = Editor.open(root, "25/1", FRAMES)
    edit.add_programme(10, 40, "programme-01", "First programme")
    edit.save()
    seen = []
    result = export_programme(root, "programme-01", progress=seen.append)
    assert result.ok, result.errors
    assert result.output == root / "derivatives" / "programme-01.mkv"
    assert frame_hashes(result.output) == hashes[10:40]
    assert raw_audio(result.output) == audio[10 * 1920 * BLOCK : 40 * 1920 * BLOCK]
    assert result.checks["video_frames_match"] and result.checks["audio_matches"] and result.checks["audio_aligned"]
    assert all(result.checks["format_preserved"].values()), result.checks["format_preserved"]
    exported = probe_master(result.output)
    assert (exported.video_codec, exported.audio_codec) == ("ffv1", "pcm_s16le")
    assert exported.field_order in ("tt", "tb"), "still top field first, as in the master"
    assert exported.video_start_us == 0
    assert seen and seen[-1] == 1.0
    sidecar = json.loads(result.sidecar.read_text())
    assert sidecar["schema_version"] == 1 and sidecar["checks"]["ok"] and sidecar["programme"]["ranges"]
    assert sha256(root / "master.mkv") == digest, "the master must be byte-for-byte unchanged"

    again = export_programme(root, "programme-01")
    assert not again.ok and "already exists" in again.errors[0]
    assert frame_hashes(result.output) == hashes[10:40], "a refused export leaves the first one alone"
    assert not list((root / "derivatives").glob(".*partial*"))


def test_cut_section_chapters_and_tags(clean):
    root, digest, hashes, audio = clean
    (root / "tape.json").write_text(json.dumps({"tape": "Blue tape", "checks": "pass"}))
    edit = Editor.open(root, "25/1", FRAMES)
    edit.add_programme(30, 90, "wedding", "The Wedding")
    edit.cut_out("wedding", 50, 60)
    edit.add_chapter("wedding", 30, "Arrivals")
    edit.add_chapter("wedding", 70, "Speeches; part = 2")
    edit.set_metadata("wedding", "comment", "Camera: dad")
    edit.save()
    result = export_programme(root, "wedding")
    assert result.ok, result.errors
    assert frame_hashes(result.output) == hashes[30:50] + hashes[60:90]
    cut = audio[30 * 1920 * BLOCK : 50 * 1920 * BLOCK] + audio[60 * 1920 * BLOCK : 90 * 1920 * BLOCK]
    assert raw_audio(result.output) == cut
    probe = json.loads(
        subprocess.run(
            ["ffprobe", "-v", "error", "-show_chapters", "-show_format", "-of", "json", str(result.output)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout  # fmt: skip
    )
    chapters = [(round(float(c["start_time"]), 3), c["tags"]["title"]) for c in probe["chapters"]]
    assert chapters == [(0.0, "Arrivals"), (1.2, "Speeches; part = 2")], "frame 70 is 30 frames into the export"
    tags = {key.lower(): value for key, value in probe["format"]["tags"].items()}
    assert tags["title"] == "The Wedding" and tags["comment"] == "Camera: dad"
    assert sha256(root / "master.mkv") == digest


def test_splitting_a_tape_loses_and_repeats_nothing(clean, tmp_path):
    source, digest, hashes, audio = clean
    root = tmp_path / "Tape-001"
    root.mkdir()
    (root / "master.mkv").symlink_to(source / "master.mkv")
    edit = Editor.open(root, "25/1", FRAMES)
    edit.split_tape([33, 71], names=["one", "two", "three"])
    edit.save()
    results = export_batch(root)
    assert [r.ok for r in results] == [True, True, True], [r.errors for r in results]
    assert sum((frame_hashes(r.output) for r in results), []) == hashes
    assert b"".join(raw_audio(r.output) for r in results) == audio
    assert sha256(source / "master.mkv") == digest


def test_real_capture_timing_is_followed_not_assumed(real):
    root, digest, hashes, audio = real
    info = probe_master(root / "master.mkv")
    index = load_frame_index(root, info)
    assert index.count == FRAMES and index.pts_us[0] == 137000 and info.audio_start_us == 150000
    assert index.pts_us[-1] != 137000 + 99 * 40000, "this master does not run at exactly 25 fps"
    assert load_frame_index(root, info).pts_us == index.pts_us, "the cached index is reused"
    edit = Editor.open(root, "25/1", index.count)
    edit.add_programme(0, FRAMES, "whole")
    edit.add_programme(20, 80, "middle")
    edit.cut_out("middle", 40, 55)
    edit.save()
    whole, middle = export_batch(root)
    assert whole.ok and middle.ok, (whole.errors, middle.errors)
    assert frame_hashes(whole.output) == hashes
    assert raw_audio(whole.output) == audio, "sound that starts after the picture is kept whole"
    assert whole.checks["audio_offset_expected_us"] == 13000 and whole.checks["audio_aligned"]
    exported = probe_master(whole.output)
    assert exported.audio_start_us - exported.video_start_us == 13000, "the original picture-to-sound offset is kept"

    assert frame_hashes(middle.output) == hashes[20:40] + hashes[55:80]

    def samples(first, end):  # sound between the real times of two frames, sliced from the full decode
        begin = round((index.time_of(first) - 150000) * RATE / 1_000_000)
        finish = round((index.time_of(end) - 150000) * RATE / 1_000_000)
        return audio[begin * BLOCK : finish * BLOCK]

    assert raw_audio(middle.output) == samples(20, 40) + samples(55, 80)
    assert sha256(root / "master.mkv") == digest


def test_frame_index_from_capture_evidence_matches_the_master(real):
    root, *_ = real
    info = probe_master(root / "master.mkv")
    from_master = load_frame_index(root, info, use_cache=False)
    assert from_master.source == "master packet list"
    assert from_master.total_samples == 4 * RATE and from_master.sample_at(150000) == 0
    listing = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "packet=stream_index,pts_time,dts_time,duration_time,size",
         "-of", "compact=p=0", str(root / "master.mkv")],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    with (root / "packets.jsonl").open("w") as evidence:  # the shape the capture engine records
        for line in listing.splitlines():
            evidence.write(json.dumps({"observed_at": 0.0, **dict(item.split("=", 1) for item in line.split("|"))}))
            evidence.write("\n")
    from_evidence = load_frame_index(root, info, use_cache=False)
    assert from_evidence.source.startswith("capture evidence")
    assert from_evidence.pts_us == from_master.pts_us
    assert from_evidence.audio_samples == from_master.audio_samples
    (root / "packets.jsonl").write_text('{"stream_index": "0", "pts_time": "0.137000"}\n')
    assert load_frame_index(root, info, use_cache=False).source == "master packet list", (
        "incomplete evidence is not used"
    )
    (root / "packets.jsonl").unlink()


def test_verification_rejects_a_wrong_export(clean, tmp_path):
    root, _, _, _ = clean
    info = probe_master(root / "master.mkv")
    index = load_frame_index(root, info)
    edit = Editor(session_root=tmp_path)
    right = edit.add_programme(10, 30, "right")
    shifted = edit.add_programme(11, 31, "shifted")
    output = tmp_path / "shifted.mkv"
    spans = plan_spans(shifted, index)
    command = build_export_command(info, spans, output, [audio_landing(info, index, span) for span in spans])
    subprocess.run(command, check=True, capture_output=True)
    assert verify_export(info, index, spans, output)["ok"]
    checks = verify_export(info, index, plan_spans(right, index), output)
    assert not checks["ok"] and not checks["video_frames_match"] and not checks["audio_matches"]


def test_export_never_targets_a_master(clean, tmp_path):
    root, digest, _, _ = clean
    info = probe_master(root / "master.mkv")
    index = load_frame_index(root, info)
    programme = Editor(session_root=tmp_path).add_programme(0, 5, "x")
    for target in (root / "master.mkv", tmp_path / "master.mkv"):
        with pytest.raises(Exception, match="never be written over a master"):
            build_export_command(info, plan_spans(programme, index), target, [(0, 0)])
    bad = export_programme(root, programme, output_name="../master")
    assert not bad.ok
    assert sha256(root / "master.mkv") == digest


def test_cancel_and_failures_leave_nothing_behind(clean, tmp_path):
    source, _, _, _ = clean
    root = tmp_path / "Tape-009"
    root.mkdir()
    (root / "master.mkv").symlink_to(source / "master.mkv")
    edit = Editor.open(root, "25/1", FRAMES)
    edit.add_programme(0, 50, "a")
    edit.save()
    stop = threading.Event()
    stop.set()
    result = export_programme(root, "a", cancel=stop)
    assert result.cancelled and not result.ok
    assert not list((root / "derivatives").glob("*.mkv")) and not list((root / "derivatives").glob(".*.mkv"))
    missing = export_programme(root, "no-such-programme")
    assert not missing.ok and "no programme" in missing.errors[0]
    past_end = export_programme(root, Editor(session_root=root).add_programme(90, 500, "too-long"))
    assert not past_end.ok and "past the end" in past_end.errors[0]


def test_waveform_is_built_cached_and_finds_nothing_silent(clean):
    root, digest, _, _ = clean
    wave = build_waveform(root)
    assert 95 <= len(wave) <= 101 and wave.bucket_us == 40000
    assert max(wave.high) > 1000 and min(wave.low) < -1000
    assert load_waveform(root) is not None
    assert len(wave.columns(0, 4_000_000, 20)) == 20
    assert wave.quiet_spans() == []
    assert sha256(root / "master.mkv") == digest
