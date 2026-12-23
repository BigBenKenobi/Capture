"""End-to-end conversion against synthetic PAL masters, using the installed FFmpeg.

These run in the cloud.  They prove the commands work, outputs validate, masters
are untouched and jobs survive interruption.  They do not assess picture quality
on real tape: restoration tuning on VHS footage stays pending.
"""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest

from capture.conversion import jobqueue
from capture.conversion.benchmark import benchmark_deinterlacers
from capture.conversion.command import Chapter, ConversionError, JobSpec, build_plan, probe_json, probe_source
from capture.conversion.jobqueue import CANCELLED, DONE, FAILED, WAITING, ConversionQueue
from capture.conversion.preview import audio_command, last_frame, picture_command
from capture.conversion.profiles import PROFILES, recipe_for
from capture.conversion.recipe import AudioOutput, Recipe, SourceInfo, VideoOutput
from capture.conversion.runner import (
    Cancelled,
    Control,
    QueueWorker,
    RunnerSettings,
    record_path,
    run_spec,
    spec_from_record,
)
from capture.conversion.validate import content_hashes, validate_output
from capture.restoration.analysis import measure_levels
from capture.restoration.audio import AudioRestoration, AudioTiming, Channels, Hum, Limiter, Loudness, NoiseReduction
from capture.restoration.deinterlace import Deinterlace
from capture.restoration.video import ChromaShift, Denoise, Edges, Levels, Sharpen, VideoRestoration

pytestmark = pytest.mark.ffmpeg

TFF = SourceInfo(field_order="tff", field_order_evidence="synthetic source")
MASTER_OPTIONS = ["-c:v", "ffv1", "-level", "3", "-slicecrc", "1", "-pix_fmt", "yuv422p", "-c:a", "pcm_s16le"]


@pytest.fixture(scope="module")
def settings():
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are not installed")
    found = RunnerSettings.detect()
    assert found.capabilities.available, found.capabilities.error
    return found


def ffmpeg(settings, *arguments):
    subprocess.run([settings.tools.ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y", *arguments], check=True)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def make_master(settings, folder, *, seconds=4, video=None, audio=None):
    """A PAL master like the recorder's: 720x576 interlaced TFF FFV1 4:2:2, 48 kHz stereo PCM, Matroska."""
    folder.mkdir(parents=True, exist_ok=True)
    video = video or "testsrc2=s=720x576:r=50,format=yuv422p,tinterlace=interleave_top,fieldorder=tff,setsar=16/15"
    audio = audio or "sine=f=440:r=48000,pan=stereo|c0=0.5*c0|c1=0.25*c0"
    master = folder / "master.mkv"
    ffmpeg(
        settings,
        "-f",
        "lavfi",
        "-i",
        video,
        "-f",
        "lavfi",
        "-i",
        audio,
        "-t",
        str(seconds),
        *MASTER_OPTIONS,
        str(master),
    )
    return master


@pytest.fixture(scope="module")
def master(settings, tmp_path_factory):
    return make_master(settings, tmp_path_factory.mktemp("tape") / "Tape-001")


def lossless(source=TFF, **changes) -> Recipe:
    """A restored-category recipe every FFmpeg build can encode (FFV1 + PCM), for filter tests."""
    return replace(recipe_for("restored-hq", source), **changes)


def viewing(settings, source=TFF, **changes) -> Recipe:
    """A viewing recipe using whichever lossy encoder this FFmpeg has."""
    choices = [
        VideoOutput(codec="libx264", quality=20, speed="ultrafast"),
        VideoOutput(codec="libsvtav1", quality=35, speed="10"),
    ]
    for video in choices:
        if video.codec in settings.capabilities.encoders:
            return replace(recipe_for("viewing-h264", source), video=video, **changes)
    pytest.skip("this FFmpeg has neither libx264 nor libsvtav1")


def convert(settings, master, recipe, name, **spec):
    output = master.parent / "derivatives" / f"{name}.{recipe.container}"
    record = run_spec(JobSpec(master, output, recipe, **spec), settings)
    return output, record


def stream(path, kind, settings):
    return next(s for s in probe_json(path, settings.tools)["streams"] if s["codec_type"] == kind)


def stats(settings, path, filters="", frames=1):
    """Mean Y, U, V of decoded frames after optional filters."""
    chain = (filters + "," if filters else "") + "signalstats,metadata=print:file=-"
    result = subprocess.run(
        [
            settings.tools.ffmpeg,
            "-v",
            "error",
            "-i",
            str(path),
            "-vf",
            chain,
            "-frames:v",
            str(frames),
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return [
        tuple(float(value) for value in re.findall(rf"signalstats\.{name}AVG=([\d.]+)", result.stdout))[:frames]
        for name in "YUV"
    ]


def audio_samples(settings, path, channel=0):
    """Decoded 16-bit samples of one channel."""
    import array

    raw = subprocess.run(
        [
            settings.tools.ffmpeg,
            "-v",
            "error",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-f",
            "s16le",
            "-c:a",
            "pcm_s16le",
            "-",
        ],
        capture_output=True,
        check=True,
    ).stdout
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) // 4 * 4])
    return samples[channel::2]


# ------------------------------------------------------------------ profiles


def test_openh264_stands_in_for_x264_and_quality_follows_the_setting(settings, master):
    if "libopenh264" not in settings.capabilities.encoders:
        pytest.skip("this FFmpeg has no OpenH264 encoder")
    without_x264 = replace(settings.capabilities, encoders=settings.capabilities.encoders - {"libx264"})
    recipe, notes = without_x264.adapt(recipe_for("viewing-h264", TFF))
    assert recipe.video.codec == "libopenh264" and "OpenH264" in notes[0]
    assert not recipe.problems() and not settings.capabilities.missing(recipe)
    sizes = []
    for quality in (recipe.video.quality, 34):
        chosen = replace(recipe, video=replace(recipe.video, quality=quality))
        output, record = convert(settings, master, chosen, f"openh264-{quality}")
        assert record["validation"]["passed"] and record["recipe"]["video"]["codec"] == "libopenh264"
        video = probe_json(output, settings.tools)["streams"][0]
        assert (video["codec_name"], video["pix_fmt"], video["avg_frame_rate"]) == ("h264", "yuv420p", "50/1")
        sizes.append(output.stat().st_size)
    assert sizes[0] > sizes[1] * 1.5  # The quality number really drives the encoder.


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_every_export_profile_converts_validates_and_leaves_the_master_alone(settings, master, profile):
    # Where x264 is missing (stock Fedora) the H.264 profiles run on OpenH264, as they do in the app.
    recipe, _ = settings.capabilities.adapt(recipe_for(profile, TFF))
    missing = settings.capabilities.missing(recipe)
    if missing:
        pytest.skip("; ".join(missing))
    before = sha256(master)
    output, record = convert(settings, master, recipe, f"profile-{profile}")
    assert output.exists() and not jobqueue.partial_path(output).exists()
    assert record["validation"]["passed"] and record["master_unchanged"]
    names = {check["name"] for check in record["validation"]["checks"]}
    assert {
        "container",
        "frame size",
        "pixel aspect ratio",
        "display aspect ratio",
        "duration",
        "decodes cleanly",
    } <= names
    if recipe.passthrough():
        assert "identical to master" in names
    else:
        assert {
            "colour matrix",
            "colour primaries",
            "transfer characteristics",
            "colour range",
            "interlacing flag",
        } <= names
    assert sha256(master) == before
    saved = json.loads(record_path(output).read_text())
    assert saved["recipe"] == recipe.to_dict() and saved["recipe_fingerprint"] == recipe.fingerprint()
    assert saved["plan"]["commands"][0][-1] == str(output) and saved["ffmpeg"].startswith("ffmpeg version")
    assert saved["source"]["bytes"] == master.stat().st_size


def test_lossless_edit_is_frame_and_sample_exact(settings, master):
    recipe = recipe_for("lossless-edit", TFF)
    output, record = convert(settings, master, recipe, "edit", start=1.0, end=2.2)
    video = stream(output, "video", settings)
    assert (video["codec_name"], video["pix_fmt"], video["width"], video["height"]) == ("ffv1", "yuv422p", 720, 576)
    assert int(video.get("nb_read_frames") or 0) in (0, 30)
    # Independently of the runner's own check: the same 30 frames and 57600 samples, bit for bit.
    assert content_hashes(output, settings.tools) == content_hashes(master, settings.tools, start=1.0, duration=1.2)
    assert content_hashes(output, settings.tools) != content_hashes(master, settings.tools, start=1.04, duration=1.2)
    frames = subprocess.run(
        [
            settings.tools.ffprobe,
            "-v",
            "error",
            "-count_frames",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=nb_read_frames",
            "-of",
            "csv=p=0",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert frames.stdout.strip().rstrip(",") == "30"
    assert len(audio_samples(settings, output)) == 57600


def test_preservation_copy_is_identical_to_the_master(settings, master):
    output, record = convert(settings, master, recipe_for("preservation-copy", TFF), "copy")
    assert content_hashes(output, settings.tools) == content_hashes(master, settings.tools)
    assert stream(output, "video", settings)["sample_aspect_ratio"] == "16:15"


# ------------------------------------------------------------------ picture


def test_a_master_whose_first_frame_arrived_late_still_converts(settings, master, tmp_path):
    """Seen with a USB-Live2 on the em28xx driver: picture from 0.608 s, sound a second later."""
    late = tmp_path / "Tape-late" / "master.mkv"
    late.parent.mkdir()
    ffmpeg(
        settings,
        *("-itsoffset", "0.608", "-i", str(master), "-itsoffset", "1.608", "-i", str(master)),
        *("-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-copyts", "-t", "4.608", str(late)),
    )
    container = probe_json(late, settings.tools)["format"]
    assert float(container["start_time"]) == pytest.approx(0.608, abs=0.002)
    length = float(container["duration"]) - 0.608
    assert probe_source(late, settings.tools).duration == pytest.approx(length, abs=0.002)

    output, _ = convert(settings, late, settings.capabilities.adapt(recipe_for("viewing-h264", TFF))[0], "late-start")
    assert float(probe_json(output, settings.tools)["format"]["duration"]) == pytest.approx(length, abs=0.1)
    # The sound keeps its place against the picture.
    gap = float(stream(output, "audio", settings)["start_time"]) - float(
        stream(output, "video", settings)["start_time"]
    )
    assert gap == pytest.approx(1.0, abs=0.03)
    copied, _ = convert(settings, late, recipe_for("preservation-copy", TFF), "late-copy")
    assert float(probe_json(copied, settings.tools)["format"]["duration"]) == pytest.approx(length, abs=0.1)


def test_square_pixel_and_widescreen_shapes(settings, master):
    square = lossless(video=VideoOutput(codec="ffv1", pix_fmt="yuv422p", square_pixels=True))
    output, _ = convert(settings, master, square, "square", end=0.4)
    video = stream(output, "video", settings)
    assert (video["width"], video["height"], video["display_aspect_ratio"]) == (768, 576, "4:3")
    wide = replace(square, source=replace(TFF, display_aspect="16:9"))
    output, _ = convert(settings, master, wide, "wide", end=0.4)
    video = stream(output, "video", settings)
    assert (video["width"], video["height"], video["display_aspect_ratio"]) == (1024, 576, "16:9")
    anamorphic = lossless(source=replace(TFF, display_aspect="16:9"))
    output, _ = convert(settings, master, anamorphic, "anamorphic", end=0.4)
    video = stream(output, "video", settings)
    assert (video["width"], video["sample_aspect_ratio"], video["display_aspect_ratio"]) == (720, "64:45", "16:9")
    upscaled = lossless(video=VideoOutput(codec="ffv1", pix_fmt="yuv422p", square_pixels=True, scale_height=1080))
    output, _ = convert(settings, master, upscaled, "upscaled", end=0.2)
    assert (stream(output, "video", settings)["width"], stream(output, "video", settings)["height"]) == (1440, 1080)


def test_single_and_double_rate_deinterlacing(settings, master):
    for method in ("bwdif", "yadif", "w3fdif", "estdif"):
        for rate, expected in (("single", "25/1"), ("double", "50/1")):
            recipe = lossless(deinterlace=Deinterlace(method=method, rate=rate))
            output, record = convert(settings, master, recipe, f"{method}-{rate}", end=0.4)
            video = stream(output, "video", settings)
            assert video["avg_frame_rate"] == expected and video["field_order"] == "progressive"
            assert record["validation"]["passed"]


def test_the_field_order_given_is_the_one_used(settings, master, tmp_path):
    """Deinterlacing a TFF master as TFF rebuilds the original motion; as BFF it visibly does not."""
    reference = "testsrc2=s=720x576:r=50,format=yuv422p"
    scores = {}
    for order in ("tff", "bff"):
        recipe = lossless(SourceInfo(field_order=order), video=VideoOutput(codec="ffv1", pix_fmt="yuv422p"))
        output, _ = convert(settings, master, recipe, f"order-{order}", end=1.0)
        result = subprocess.run(
            [
                settings.tools.ffmpeg,
                "-v",
                "info",
                "-nostats",
                "-i",
                str(output),
                "-f",
                "lavfi",
                "-i",
                reference,
                "-frames:v",
                "40",
                "-filter_complex",
                "[0:v][1:v]psnr",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        scores[order] = float(re.search(r"average:([\d.]+)", result.stderr).group(1))
    assert scores["tff"] > scores["bff"] + 3, scores


def test_interlaced_output_keeps_each_fields_colour_and_flag(settings, tmp_path):
    """Top field red, bottom field blue.  Progressive chroma subsampling would smear them into purple."""
    fields = (
        "color=c=red:s=720x576:r=50,format=yuv422p[a];color=c=blue:s=720x576:r=50,format=yuv422p[b];"
        "[a][b]interleave,tinterlace=interleave_top,setsar=16/15"
    )
    master = make_master(settings, tmp_path / "Tape-fields", seconds=1, video=fields)
    kept = Deinterlace(method="none")
    recipe = lossless(
        deinterlace=kept,
        video=VideoOutput(codec="ffv1", pix_fmt="yuv420p"),
        video_restoration=VideoRestoration(denoise=Denoise(2, 2, 2, 2), sharpen=Sharpen(0.3)),
    )
    output, record = convert(settings, master, recipe, "fields")
    assert stream(output, "video", settings)["field_order"] in ("tt", "tb")
    (_, _), (top_u, bottom_u), (top_v, bottom_v) = stats(settings, output, "separatefields", frames=2)
    assert top_v > 200 and top_u < 110, "the top field is still pure red"
    assert bottom_u > 200 and bottom_v < 125, "the bottom field is still pure blue"

    if "libx264" in settings.capabilities.encoders:
        h264 = replace(
            recipe_for("viewing-h264", SourceInfo(field_order="bff")),
            deinterlace=kept,
            video=VideoOutput(codec="libx264", quality=18, speed="ultrafast"),
            video_restoration=VideoRestoration(),
        )
        output, record = convert(settings, master, h264, "fields-h264")
        assert stream(output, "video", settings)["field_order"] in ("bb", "bt") and record["validation"]["passed"]


def test_levels_and_colour_adjustments_do_what_they_say(settings, tmp_path):
    grey = "color=c=0x606060:s=720x576:r=25,format=yuv422p,setsar=16/15"
    master = make_master(settings, tmp_path / "Tape-grey", seconds=1, video=grey)
    (source_y,), (source_u,), (source_v,) = stats(settings, master)
    off = Deinterlace(method="none")

    def result(levels, pix_fmt="yuv422p"):
        recipe = lossless(
            deinterlace=off,
            video=VideoOutput(codec="ffv1", pix_fmt=pix_fmt),
            video_restoration=VideoRestoration(levels=levels),
        )
        output, _ = convert(settings, master, recipe, f"levels-{abs(hash((levels, pix_fmt)))}")
        (y,), (u,), (v,) = stats(settings, output)
        return y, u, v

    y, u, v = result(Levels(black=32, white=235))
    assert y == pytest.approx(16 + (source_y - 32) * 219 / 203, abs=1) and (u, v) == (source_u, source_v)
    y, u, v = result(Levels(brightness=0.1))
    assert y == pytest.approx(source_y + 21.9, abs=1)
    y, u, v = result(Levels(gamma=2.0))
    assert y == pytest.approx(16 + 219 * ((source_y - 16) / 219) ** 0.5, abs=1)
    y, u, v = result(Levels(temperature=1.0))
    assert (y, u, v) == (source_y, source_u - 10, source_v + 10)
    y, u, v = result(Levels(tint=-1.0))
    assert (u, v) == (source_u - 8, source_v - 8)
    # The same table at 10 bits lands on the same picture level.
    y, u, v = result(Levels(black=32, white=235), "yuv422p10le")
    assert y / 4 == pytest.approx(16 + (source_y - 32) * 219 / 203, abs=1)

    colour = "color=c=0xa04060:s=720x576:r=25,format=yuv422p,setsar=16/15"
    tinted = make_master(settings, tmp_path / "Tape-colour", seconds=1, video=colour)
    recipe = lossless(
        deinterlace=off,
        video=VideoOutput(codec="ffv1", pix_fmt="yuv422p"),
        video_restoration=VideoRestoration(levels=Levels(saturation=0.0)),
    )
    output, _ = convert(settings, tinted, recipe, "mono")
    (_,), (u,), (v,) = stats(settings, output)
    assert (u, v) == (128, 128)


def test_crop_mask_and_full_restoration_chain(settings, master):
    recipe = lossless(
        video_restoration=VideoRestoration(
            crop=Edges(left=8, right=8),
            mask=Edges(bottom=16),
            border="black",
            chroma_shift=ChromaShift(-1, 0),
            denoise=Denoise(2, 3, 3, 4),
            levels=Levels(contrast=1.05, saturation=1.1),
            sharpen=Sharpen(0.3),
        )
    )
    output, record = convert(settings, master, recipe, "full-chain", end=0.4)
    video = stream(output, "video", settings)
    assert (video["width"], video["height"], video["pix_fmt"]) == (704, 576, "yuv422p10le")
    (masked_y,), _, _ = stats(settings, output, "crop=704:16:0:560")
    (picture_y,), _, _ = stats(settings, output, "crop=704:16:0:400")
    assert masked_y == pytest.approx(64, abs=1) and picture_y > 100  # 10-bit black border, picture above it
    stages = [step["stage"] for step in record["plan"]["video_filters"]]
    assert stages.index("crop") < stages.index("deinterlace") < stages.index("denoise") < stages.index("borders")
    mirrored = replace(recipe, video_restoration=replace(recipe.video_restoration, border="mirror"))
    output, _ = convert(settings, master, mirrored, "mirror", end=0.2)
    (mirror_y,), _, _ = stats(settings, output, "crop=704:16:0:560")
    assert mirror_y > 100


def test_neutral_restoration_changes_no_pixel(settings, master):
    """With every filter at its default, a kept-interlaced 4:2:2 export decodes identically to the master."""
    recipe = lossless(
        deinterlace=Deinterlace(method="none"),
        video=VideoOutput(codec="ffv1", pix_fmt="yuv422p"),
        audio=AudioOutput(codec="pcm_s16le"),
    )
    output, _ = convert(settings, master, recipe, "neutral")
    assert content_hashes(output, settings.tools) == content_hashes(master, settings.tools)
    assert stream(output, "video", settings)["color_space"] == "bt470bg"


def test_colour_conversion_to_bt709_is_tagged_and_validated(settings, master):
    recipe = lossless(video=VideoOutput(codec="ffv1", pix_fmt="yuv422p", colour="bt709"))
    output, record = convert(settings, master, recipe, "bt709", end=0.4)
    video = stream(output, "video", settings)
    assert (video["color_space"], video["color_primaries"], video["color_transfer"]) == ("bt709", "bt709", "bt709")
    assert any(step["stage"] == "colour-conversion" for step in record["plan"]["video_filters"])


def test_viewing_copy_carries_chapters_metadata_and_colour_tags(settings, master):
    recipe = viewing(settings)
    output, record = convert(
        settings,
        master,
        recipe,
        "chapters",
        start=1.0,
        end=3.0,
        chapters=(Chapter(0.5, "Before"), Chapter(1.0, "Arrival"), Chapter(2.0, "Cake; candles=8")),
        metadata={"title": "Wedding 1994"},
    )
    data = probe_json(output, settings.tools)
    assert [(c["start_time"], c["tags"]["title"]) for c in data["chapters"]] == [
        ("0.000000", "Arrival"),
        ("1.000000", "Cake; candles=8"),
    ]
    assert data["format"]["tags"]["title"] == "Wedding 1994"
    video = stream(output, "video", settings)
    assert (video["color_space"], video["color_primaries"], video["color_transfer"], video["color_range"]) == (
        "bt470bg",
        "bt470bg",
        "smpte170m",
        "tv",
    )
    assert video["avg_frame_rate"] == "50/1" and float(data["format"]["duration"]) == pytest.approx(2.0, abs=0.1)
    assert not list(output.parent.glob("*.chapters.txt"))


# ------------------------------------------------------------------ sound


@pytest.fixture(scope="module")
def click_master(settings, tmp_path_factory):
    """Silence with a 10 ms burst of tone starting exactly at 1.000 s."""
    audio = "sine=f=1000:r=48000,volume='if(between(t,1,1.01),4,0)':eval=frame,pan=stereo|c0=c0|c1=c0"
    return make_master(
        settings,
        tmp_path_factory.mktemp("click") / "Tape-click",
        seconds=3,
        audio=audio.replace("eval=frame", "eval=frame").replace(
            "sine=f=1000:r=48000", "sine=f=1000:r=48000:samples_per_frame=48"
        ),
    )


def click_time(settings, path):
    samples = audio_samples(settings, path)
    return next(index for index, value in enumerate(samples) if abs(value) > 2000) / 48000


def test_audio_offset_moves_sound_the_right_way(settings, click_master):
    assert click_time(settings, click_master) == pytest.approx(1.0, abs=0.002)
    for offset, expected in ((120.0, 0.88), (-80.0, 1.08)):
        recipe = lossless(
            audio=AudioOutput(codec="pcm_s16le"),
            audio_restoration=AudioRestoration(timing=AudioTiming(offset_ms=offset)),
        )
        output, _ = convert(settings, click_master, recipe, f"offset-{int(offset)}")
        # Positive offset = the sound was late, so it now arrives earlier.
        assert click_time(settings, output) == pytest.approx(expected, abs=0.002)
    section = lossless(
        audio=AudioOutput(codec="pcm_s16le"), audio_restoration=AudioRestoration(timing=AudioTiming(offset_ms=120.0))
    )
    output, _ = convert(settings, click_master, section, "offset-section", start=0.52, end=2.0)
    assert click_time(settings, output) == pytest.approx(1.0 - 0.52 - 0.12, abs=0.002)


def test_drift_correction_changes_audio_length_by_exactly_the_drift(settings, click_master):
    drift = 36000.0  # exaggerated: 10 ms per second, so a 3 s clip shows it clearly
    recipe = lossless(
        audio=AudioOutput(codec="pcm_s16le"),
        audio_restoration=AudioRestoration(timing=AudioTiming(drift_ms_per_hour=drift)),
    )
    with pytest.raises(ConversionError):
        convert(settings, click_master, recipe, "drift-too-big")  # outside the allowed range
    recipe = lossless(
        audio=AudioOutput(codec="pcm_s16le"),
        audio_restoration=AudioRestoration(timing=AudioTiming(drift_ms_per_hour=3600.0)),
    )
    output, _ = convert(settings, click_master, recipe, "drift")
    # Sound that fell 1 ms behind per second is pulled forward: the click at 1.000 s lands at 0.999 s.
    assert click_time(settings, output) == pytest.approx(1.0 / 1.001, abs=0.0003)
    assert len(audio_samples(settings, output)) == pytest.approx(3 * 48000 / 1.001, abs=64)


def test_channel_hum_noise_loudness_and_limiter(settings, master, tmp_path):
    # The master's left channel is twice as loud as its right.
    left_only = lossless(audio_restoration=AudioRestoration(channels=Channels("left")))
    output, _ = convert(settings, master, left_only, "left", end=1.0)
    levels = measure_levels(output, settings.tools.ffmpeg)
    assert levels[0].rms_db == pytest.approx(levels[1].rms_db, abs=0.1)
    balanced = lossless(audio_restoration=AudioRestoration(channels=Channels("stereo", right_gain_db=6.02)))
    output, _ = convert(settings, master, balanced, "balanced", end=1.0)
    levels = measure_levels(output, settings.tools.ffmpeg)
    assert levels[0].rms_db == pytest.approx(levels[1].rms_db, abs=0.1)

    hum = (
        "sine=f=50:r=48000,volume=0.5[h];sine=f=1000:r=48000,volume=0.1[t];"
        "[h][t]amix=normalize=0,pan=stereo|c0=c0|c1=c0"
    )
    hummy = make_master(settings, tmp_path / "Tape-hum", seconds=4, audio=hum)
    cleaned = lossless(audio_restoration=AudioRestoration(hum=Hum(enabled=True, harmonics=3, highpass_hz=30)))
    output, _ = convert(settings, hummy, cleaned, "dehum")
    before = measure_levels(hummy, settings.tools.ffmpeg, start=2.0)[0].rms_db
    after = measure_levels(output, settings.tools.ffmpeg, start=2.0)[0].rms_db
    assert after < before - 10  # the 50 Hz hum dominated; the 1 kHz tone survives
    band = ["bandpass=f=1000:width_type=q:w=5"]
    tone_before = measure_levels(hummy, settings.tools.ffmpeg, start=2.0, filters=band)[0].rms_db
    tone_after = measure_levels(output, settings.tools.ffmpeg, start=2.0, filters=band)[0].rms_db
    assert tone_after == pytest.approx(tone_before, abs=0.5)

    quiet = AudioRestoration(
        noise=NoiseReduction(reduction_db=12),
        loudness=Loudness(enabled=True, target_lufs=-16.0),
        limiter=Limiter(enabled=True, ceiling_db=-1.0),
    )
    output, record = convert(settings, master, lossless(audio_restoration=quiet), "loud")
    measured = record["recipe"]["audio_restoration"]["loudness"]["measured"]
    assert set(measured) == {"input_i", "input_tp", "input_lra", "input_thresh", "target_offset"}
    assert "measured_I=" in " ".join(record["plan"]["audio_filters"])
    check = subprocess.run(
        [
            settings.tools.ffmpeg,
            "-hide_banner",
            "-nostats",
            "-i",
            str(output),
            "-af",
            "ebur128=peak=true",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stderr
    integrated = float(re.findall(r"I:\s+(-?[\d.]+) LUFS", check)[-1])
    assert integrated == pytest.approx(-16.0, abs=1.0)
    assert max(level.peak_db for level in measure_levels(output, settings.tools.ffmpeg)) <= -0.9

    clipped = "sine=f=440:r=48000,volume=30dB,pan=stereo|c0=c0|c1=0.1*c0"
    harsh = make_master(settings, tmp_path / "Tape-clipped", seconds=1, audio=clipped)
    left, right = measure_levels(harsh, settings.tools.ffmpeg)
    assert left.clipped and not right.clipped


# ------------------------------------------------------------------ previews


def test_before_after_and_split_previews(settings, master):
    probe = probe_source(master, settings.tools)
    recipe = replace(
        recipe_for("viewing-h264", TFF),
        video_restoration=VideoRestoration(
            mask=Edges(bottom=8), denoise=Denoise(2, 2, 3, 3), levels=Levels(saturation=0.0)
        ),
    )
    pictures = {}
    for mode in ("before", "after", "split"):
        command, width, height = picture_command(recipe, master, probe, 2.0, mode=mode, tools=settings.tools)
        data = subprocess.run(command, capture_output=True, check=True).stdout
        assert (width, height) == (576, 432)
        pictures[mode] = last_frame(data, width, height)
        assert pictures[mode] is not None and len(pictures[mode]) == 576 * 432 * 3

    def colourfulness(picture, column):
        row = 200 * 576 * 3
        red, green, blue = picture[row + column * 3 : row + column * 3 + 3]
        return max(red, green, blue) - min(red, green, blue)

    assert colourfulness(pictures["before"], 60) > 100 and colourfulness(pictures["after"], 60) < 12
    # Split screen: untouched colour on the left half, restored (here: desaturated) on the right.
    assert colourfulness(pictures["split"], 60) > 100 and colourfulness(pictures["split"], 500) < 12
    assert last_frame(b"", 576, 432) is None

    for processed in (False, True):
        clip = subprocess.run(
            audio_command(recipe, master, 1.0, 0.5, processed=processed, tools=settings.tools),
            capture_output=True,
            check=True,
        ).stdout
        assert clip[:4] == b"RIFF" and len(clip) > 0.5 * 48000 * 4 * 0.9


def test_deinterlacer_benchmark_reports_speeds(settings, master):
    results = benchmark_deinterlacers(master, "tff", tools=settings.tools, seconds=0.4, methods=("bwdif", "yadif"))
    assert [(r.method, r.rate) for r in results] == [
        ("bwdif", "single"),
        ("bwdif", "double"),
        ("yadif", "single"),
        ("yadif", "double"),
    ]
    assert all(not r.error and r.frames_per_second > 0 for r in results)
    assert results[1].frames == 2 * results[0].frames


# ------------------------------------------------------------------ safety and failures


def test_validation_rejects_a_file_that_is_not_what_was_asked_for(settings, master):
    recipe = lossless(deinterlace=Deinterlace(rate="single"))
    output, record = convert(settings, master, recipe, "for-validation", end=1.0)
    probe = probe_source(master, settings.tools)
    spec = JobSpec(master, output, recipe, end=1.0)
    right = build_plan(spec, probe, tools=settings.tools).expected
    assert validate_output(output, right, settings.tools).passed
    wrong = build_plan(
        replace(spec, recipe=lossless(deinterlace=Deinterlace(rate="double"))), probe, tools=settings.tools
    ).expected
    report = validate_output(output, wrong, settings.tools)
    assert not report.passed and [check.name for check in report.failures()] == ["frame rate"]
    longer = validate_output(output, replace(right, duration=3.0), settings.tools, decode=False)
    assert [check.name for check in longer.failures()] == ["duration"]

    damaged = output.with_name("damaged.mkv")
    data = bytearray(output.read_bytes())
    middle = len(data) // 2
    data[middle : middle + 4000] = bytes(4000)
    damaged.write_bytes(data)
    assert not validate_output(damaged, right, settings.tools).passed
    truncated = output.with_name("truncated.mkv")
    truncated.write_bytes(output.read_bytes()[: len(data) // 3])
    assert not validate_output(truncated, right, settings.tools).passed
    assert not validate_output(output.with_name("missing.mkv"), right, settings.tools).passed


def test_failures_leave_no_partial_file_and_never_touch_existing_files(settings, master, tmp_path):
    before = sha256(master)
    folder = master.parent / "derivatives"
    existing = folder / "already-here.mkv"
    folder.mkdir(exist_ok=True)
    existing.write_bytes(b"an earlier export")
    with pytest.raises(ConversionError, match="already exists"):
        run_spec(JobSpec(master, existing, lossless()), settings)
    assert existing.read_bytes() == b"an earlier export"
    with pytest.raises(ConversionError, match="replace the master"):
        run_spec(JobSpec(master, master, recipe_for("lossless-edit", TFF)), settings)
    with pytest.raises(ConversionError, match="cannot be found"):
        run_spec(JobSpec(master.with_name("gone.mkv"), folder / "x.mkv", lossless()), settings)
    with pytest.raises(ConversionError, match="field order"):
        run_spec(JobSpec(master, folder / "unknown-order.mkv", lossless(SourceInfo())), settings)

    broken = tmp_path / "Tape-broken" / "master.mkv"
    broken.parent.mkdir()
    broken.write_bytes(master.read_bytes()[: master.stat().st_size // 2])
    output = broken.parent / "derivatives" / "broken.mkv"
    with pytest.raises(ConversionError):
        run_spec(JobSpec(broken, output, lossless()), settings)
    assert not output.exists() and not jobqueue.partial_path(output).exists()
    assert sha256(master) == before


def test_a_read_only_master_converts(settings, tmp_path):
    master = make_master(settings, tmp_path / "Tape-readonly", seconds=1)
    master.chmod(stat.S_IRUSR)
    master.parent.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        output = tmp_path / "exports" / "copy.mkv"
        record = run_spec(JobSpec(master, output, recipe_for("lossless-edit", TFF)), settings)
        assert record["validation"]["passed"] and output.exists()
    finally:
        master.parent.chmod(stat.S_IRWXU)


def test_cancelling_removes_the_partial_file(settings, tmp_path):
    master = make_master(settings, tmp_path / "Tape-long", seconds=20)
    control = Control()
    output = master.parent / "derivatives" / "cancelled.mkv"

    def cancel_once_started(progress):
        if progress.fraction > 0.05:
            control.cancel.set()

    with pytest.raises(Cancelled):
        run_spec(
            JobSpec(master, output, lossless(deinterlace=Deinterlace(method="estdif"))),
            settings,
            control=control,
            on_progress=cancel_once_started,
        )
    assert not output.exists() and not jobqueue.partial_path(output).exists() and not record_path(output).exists()


def test_the_same_recipe_reproduces_the_same_output(settings, master):
    recipe = lossless(
        video_restoration=VideoRestoration(denoise=Denoise(2, 3, 3, 4), levels=Levels(gamma=1.1)),
        audio_restoration=AudioRestoration(loudness=Loudness(enabled=True), limiter=Limiter(enabled=True)),
    )
    first, record = convert(settings, master, recipe, "repro-1", start=0.4, end=1.6)
    again = spec_from_record(json.loads(record_path(first).read_text()), first.with_name("repro-2.mkv"))
    assert again.recipe.audio_restoration.loudness.measured is not None  # the measurement is part of the recipe
    run_spec(again, settings)
    assert content_hashes(first, settings.tools) == content_hashes(again.output, settings.tools)


# ------------------------------------------------------------------ the queue, for real


def wait_for(condition, timeout=60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def test_queue_worker_converts_records_history_and_reports_failures(settings, master, tmp_path):
    queue = ConversionQueue(tmp_path / "queue.json")
    probe = probe_source(master, settings.tools)
    good = queue.add(master, lossless(), name="Queue good", end=1.0, duration=probe.duration)
    missing = queue.add(master.with_name("gone.mkv"), lossless(), name="Queue missing")
    edit = queue.add(master, recipe_for("lossless-edit", TFF), name="Queue edit", start=1.0, end=2.0)
    changes = []
    worker = QueueWorker(queue, settings, on_change=lambda job: changes.append(job.state if job else None))
    worker.start()
    try:
        assert worker.wait_until_idle(120)
    finally:
        worker.stop()
    saved = ConversionQueue(queue.path)
    assert [saved.get(job.id).state for job in (good, missing, edit)] == [DONE, FAILED, DONE]
    assert "cannot be found" in saved.get(missing.id).error
    done = saved.get(good.id)
    assert done.progress == 1.0 and done.validation["passed"] and done.output_bytes == Path(done.output).stat().st_size
    assert Path(done.output).parent == master.parent / "derivatives" and done.attempts == 1
    history = jobqueue.read_history(master.parent / "reports" / "conversion-history.json")
    assert {Path(record["output"]["path"]).name for record in history} >= {"Queue good.mkv", "Queue edit.mkv"}
    assert "running" in changes and saved.remaining_seconds() == 0.0


def test_queue_pause_freezes_work_and_cancel_stops_it(settings, tmp_path):
    master = make_master(settings, tmp_path / "Tape-queue", seconds=30)
    queue = ConversionQueue(tmp_path / "queue.json")
    slow = lossless(deinterlace=Deinterlace(method="estdif"))
    job = queue.add(master, slow, name="Slow", duration=30.0)
    waiting = queue.add(master, slow, name="Never started", duration=30.0)
    worker = QueueWorker(queue, settings)
    worker.start()
    try:
        assert wait_for(lambda: queue.get(job.id).progress > 0.02)
        worker.pause()
        time.sleep(0.6)
        frozen = queue.get(job.id).progress
        size = jobqueue.partial_path(Path(job.output)).stat().st_size
        time.sleep(1.0)
        assert queue.get(job.id).progress == frozen
        assert jobqueue.partial_path(Path(job.output)).stat().st_size == size
        assert ConversionQueue(queue.path).paused  # the pause is remembered across a restart

        worker.resume()
        assert wait_for(lambda: queue.get(job.id).progress > frozen)
        worker.pause()  # so the next job does not start when this one is cancelled
        worker.cancel(job.id)
        assert wait_for(lambda: queue.get(job.id).state == CANCELLED)
        assert not Path(job.output).exists() and not jobqueue.partial_path(Path(job.output)).exists()
        worker.cancel(waiting.id)
        assert queue.get(waiting.id).state == CANCELLED
    finally:
        worker.stop()


def test_closing_the_application_mid_job_restarts_it_next_time(settings, tmp_path):
    master = make_master(settings, tmp_path / "Tape-restart", seconds=6)
    before = sha256(master)
    queue = ConversionQueue(tmp_path / "queue.json")
    job = queue.add(master, lossless(deinterlace=Deinterlace(method="estdif")), name="Restart", duration=6.0)
    worker = QueueWorker(queue, settings)
    worker.start()
    assert wait_for(lambda: queue.get(job.id).progress > 0.02)
    worker.stop()  # an orderly close
    assert queue.get(job.id).state == WAITING and not jobqueue.partial_path(Path(job.output)).exists()

    # A crash instead: the saved queue says "running" and a partial file is left behind.
    queue.update(job.id, state="running", progress=0.5)
    jobqueue.partial_path(Path(job.output)).parent.mkdir(exist_ok=True)
    jobqueue.partial_path(Path(job.output)).write_bytes(b"half written")
    restarted = ConversionQueue(queue.path)
    assert restarted.get(job.id).state == WAITING and restarted.get(job.id).interruptions == 1
    worker = QueueWorker(restarted, settings)
    worker.start()
    try:
        assert worker.wait_until_idle(120)
    finally:
        worker.stop()
    finished = restarted.get(job.id)
    assert finished.state == DONE and finished.validation["passed"] and Path(finished.output).exists()
    assert sha256(master) == before


def test_qtgmc_pipeline_plumbing_with_a_stand_in_for_vapoursynth(settings, master, tmp_path):
    """Proves the two-process pipe, audio mapping and validation.  It is NOT a test of QTGMC itself:
    a stand-in script produces the frames.  Real QTGMC output is pending a machine with VapourSynth."""
    stand_in = tmp_path / "vspipe"
    stand_in.write_text(
        "#!/bin/sh\n"
        f'exec "{shutil.which(settings.tools.ffmpeg)}" -v error -ss 1 -t 1 -i "{master}" '
        "-vf setfield=tff,bwdif=mode=send_field:parity=tff:deint=all -pix_fmt yuv422p -f yuv4mpegpipe -\n"
    )
    stand_in.chmod(0o755)
    piped = replace(settings, tools=replace(settings.tools, vspipe=str(stand_in)), qtgmc_available=True)
    recipe = lossless(
        deinterlace=Deinterlace(method="qtgmc", rate="double"), video=VideoOutput(codec="ffv1", pix_fmt="yuv422p")
    )
    output = master.parent / "derivatives" / "piped.mkv"
    record = run_spec(JobSpec(master, output, recipe, start=1.0, end=2.0), piped)
    assert record["validation"]["passed"] and len(record["plan"]["commands"]) == 2
    video = stream(output, "video", settings)
    assert video["avg_frame_rate"] == "50/1" and stream(output, "audio", settings)["codec_name"] == "pcm_s24le"
    assert not list(output.parent.glob("*.vpy"))

    fallen_back = master.parent / "derivatives" / "fallback.mkv"
    record = run_spec(JobSpec(master, fallen_back, recipe, start=1.0, end=2.0), settings)
    assert any("QTGMC is not available" in note for note in record["plan"]["notes"])
    assert content_hashes(fallen_back, settings.tools)["v"] == content_hashes(output, settings.tools)["v"]

    failing = tmp_path / "broken-vspipe"
    failing.write_text("#!/bin/sh\necho 'Python exception: No module named havsfunc' >&2\nexit 1\n")
    failing.chmod(0o755)
    broken = replace(piped, tools=replace(settings.tools, vspipe=str(failing)))
    with pytest.raises(ConversionError):
        run_spec(JobSpec(master, master.parent / "derivatives" / "no-qtgmc.mkv", recipe), broken)
    assert not (master.parent / "derivatives" / "no-qtgmc.mkv").exists()
    assert os.path.exists(master)
