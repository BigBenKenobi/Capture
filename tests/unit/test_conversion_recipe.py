"""Recipes, export profiles, colour and geometry (no FFmpeg needed)."""

import json
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from capture.conversion import capabilities
from capture.conversion.capabilities import Capabilities, Tools
from capture.conversion.colour import BT601_625, BT709, STANDARDS, ColourTags, output_geometry
from capture.conversion.profiles import PROFILES, matching_profile, recipe_for
from capture.conversion.recipe import AudioOutput, Recipe, RecipeError, SourceInfo, VideoOutput
from capture.restoration.audio import AudioRestoration, AudioTiming, Loudness
from capture.restoration.deinterlace import Deinterlace
from capture.restoration.video import Denoise, Edges, Levels, VideoRestoration

TFF = SourceInfo(field_order="tff", field_order_evidence="test")


def test_pal_pixel_shape_gives_exact_4_3_and_16_9_frames():
    pal = STANDARDS["PAL"]
    assert output_geometry(720, 576, pal.sar("4:3")).dar == Fraction(4, 3)
    assert output_geometry(720, 576, pal.sar("16:9")).dar == Fraction(16, 9)
    square = output_geometry(720, 576, pal.sar("4:3"), square_pixels=True)
    assert (square.width, square.height, square.sar) == (768, 576, 1)
    wide = output_geometry(720, 576, pal.sar("16:9"), square_pixels=True)
    assert (wide.width, wide.height) == (1024, 576)
    high = output_geometry(720, 576, pal.sar("4:3"), square_pixels=True, scale_height=1080)
    assert (high.width, high.height) == (1440, 1080)


def test_cropping_never_stretches_the_picture():
    cropped = output_geometry(720, 576, Fraction(16, 15), crop=(8, 8, 0, 8))
    assert (cropped.width, cropped.height, cropped.sar) == (704, 568, Fraction(16, 15))
    square = output_geometry(720, 576, Fraction(16, 15), crop=(0, 0, 0, 8), square_pixels=True)
    assert (square.width, square.height) == (768, 568)
    with pytest.raises(ValueError):
        output_geometry(720, 576, Fraction(16, 15), scale_height=1080)


def test_only_pal_is_advertised_as_supported():
    assert STANDARDS["PAL"].supported
    assert not STANDARDS["NTSC"].supported and not STANDARDS["SECAM"].supported
    assert STANDARDS["NTSC"].colour.matrix == "smpte170m" and STANDARDS["PAL"].colour.matrix == "bt470bg"
    assert "not been verified" in " ".join(recipe_for("viewing-h264", SourceInfo("NTSC", "tff")).warnings())


def test_every_built_in_profile_is_valid_once_the_field_order_is_known():
    assert set(PROFILES) == {
        "preservation-copy",
        "lossless-edit",
        "restored-hq",
        "viewing-h264",
        "viewing-h265",
        "viewing-pal-50p",
        "viewing-compatible",
        "custom",
    }
    for profile in PROFILES.values():
        assert recipe_for(profile.id, TFF).problems() == [], profile.id
        assert profile.recipe.profile == profile.id


def test_unknown_field_order_blocks_deinterlacing_instead_of_guessing():
    recipe = recipe_for("viewing-h264")
    assert recipe.source.field_order == "unknown"
    assert any("field order" in issue for issue in recipe.problems())
    # Outputs that keep the fields as they are do not need it.
    assert recipe_for("lossless-edit").problems() == []
    assert recipe_for("preservation-copy").problems() == []


def test_preservation_category_refuses_any_processing():
    base = recipe_for("lossless-edit", TFF)
    assert base.passthrough()
    changes = {
        "deinterlace": Deinterlace(),
        "video_restoration": VideoRestoration(crop=Edges(bottom=8)),
        "audio_restoration": AudioRestoration(timing=AudioTiming(offset_ms=40)),
        "video": replace(base.video, square_pixels=True),
        "container": "mp4",
        "audio": AudioOutput(codec="aac"),
    }
    for name, value in changes.items():
        assert replace(base, **{name: value}).problems(), name
    assert replace(base, video=replace(base.video, pix_fmt="yuv422p10le")).problems()
    assert replace(base, video=VideoOutput(codec="libx264")).problems()


def test_categories_stay_separate():
    restored = recipe_for("restored-hq", TFF)
    assert replace(restored, audio=AudioOutput(codec="aac"), container="mkv").problems()
    assert replace(restored, video=VideoOutput(codec="libx264", quality=22), container="mkv").problems()
    viewing = recipe_for("viewing-h264", TFF)
    assert replace(viewing, video=VideoOutput(codec="copy")).problems()
    assert replace(viewing, video=VideoOutput(codec="ffv1", pix_fmt="yuv422p"), container="mkv").problems()


def test_invalid_combinations_are_explained():
    viewing = recipe_for("viewing-h264", TFF)
    cases = [
        replace(viewing, audio=AudioOutput(codec="flac")),  # FLAC in MP4
        replace(viewing, video_restoration=VideoRestoration(crop=Edges(top=7))),
        replace(viewing, video=replace(viewing.video, quality=99)),
        replace(viewing, video=replace(viewing.video, speed="warp")),
        replace(viewing, video=replace(viewing.video, scale_height=1080)),  # resize without square pixels
        replace(viewing, deinterlace=Deinterlace(method="none"), video=VideoOutput(codec="libx265", quality=20)),
        replace(viewing, video_restoration=VideoRestoration(levels=Levels(black=200, white=100))),
        replace(viewing, source=SourceInfo("PAL", "sideways")),
        replace(viewing, source=SourceInfo("PAL", "tff", colour=ColourTags(matrix="made-up"))),
    ]
    for recipe in cases:
        issues = recipe.problems()
        assert issues and all(isinstance(issue, str) and issue for issue in issues)
    interlaced_h264 = replace(viewing, deinterlace=Deinterlace(method="none"))
    assert interlaced_h264.problems() == []


def test_recipe_round_trips_and_has_a_stable_fingerprint():
    recipe = replace(
        recipe_for("viewing-h265", TFF),
        video_restoration=VideoRestoration(mask=Edges(bottom=8), denoise=Denoise(1, 2, 3, 4), levels=Levels(gamma=1.1)),
        audio_restoration=AudioRestoration(loudness=Loudness(enabled=True, measured={"input_i": -20.0})),
        source=SourceInfo("PAL", "bff", "calibration", "16:9", BT709),
    )
    text = recipe.to_json()
    loaded = Recipe.from_json(text)
    assert loaded == recipe
    assert loaded.fingerprint() == recipe.fingerprint()
    assert replace(recipe, container="mkv").fingerprint() != recipe.fingerprint()
    data = json.loads(text)
    assert data["kind"] == "conversion-recipe" and data["schema_version"] == 1


def test_loading_tolerates_missing_and_unknown_keys_but_not_damage():
    data = recipe_for("viewing-h264", TFF).to_dict()
    data["added_in_a_later_release"] = True
    del data["audio"]
    del data["video"]["speed"]
    loaded = Recipe.from_dict(data)
    assert loaded.audio == AudioOutput() and loaded.video.speed == "slow"
    with pytest.raises(RecipeError, match="newer version"):
        Recipe.from_dict({**data, "schema_version": 99})
    with pytest.raises(RecipeError):
        Recipe.from_dict({**data, "kind": "session"})
    with pytest.raises(RecipeError, match="whole number"):
        Recipe.from_dict({**data, "video": {"quality": "high"}})
    with pytest.raises(RecipeError):
        Recipe.from_dict({**data, "video_restoration": "strong"})
    with pytest.raises(RecipeError):
        Recipe.from_json("{not json")


def test_colour_is_recorded_not_assumed():
    recipe = recipe_for("viewing-h264", TFF)
    assert recipe.source.colour is None and recipe.source.colour_tags() == BT601_625
    assert any("no colour description" in note for note in recipe.warnings())
    assert recipe.output_colour() == BT601_625
    converted = replace(recipe, video=replace(recipe.video, colour="bt709"))
    assert converted.output_colour() == BT709 and "colorspace" in converted.required_filters()
    assert "colorspace" not in recipe.required_filters()
    tagged = recipe.with_source(colour=BT709)
    assert tagged.output_colour() == BT709 and "colorspace" not in tagged.required_filters()


def test_profile_matching_ignores_the_tape_but_notices_changes():
    recipe = recipe_for("viewing-h265", SourceInfo("PAL", "bff"))
    assert matching_profile(recipe) == "viewing-h265"
    assert matching_profile(replace(recipe, video=replace(recipe.video, quality=24))) == "custom"


def test_frame_rate_follows_the_deinterlacing_rate_and_qtgmc_fallback():
    assert recipe_for("viewing-h264", TFF).output_frame_rate() == 50
    assert recipe_for("viewing-compatible", TFF).output_frame_rate() == 25
    assert recipe_for("lossless-edit", TFF).output_frame_rate() == 25
    qtgmc = replace(recipe_for("viewing-h264", TFF), deinterlace=Deinterlace(method="qtgmc", rate="single"))
    assert qtgmc.problems() == []
    assert "bwdif" in qtgmc.required_filters(qtgmc_available=False)
    assert "bwdif" not in qtgmc.required_filters(qtgmc_available=True)


FEDORA = Capabilities(encoders=frozenset({"ffv1", "libopenh264", "libsvtav1", "aac", "flac", "pcm_s16le", "pcm_s24le"}))
FULL = Capabilities(encoders=FEDORA.encoders | {"libx264", "libx265"})


def encoder_issues(recipe):
    return [issue for issue in FEDORA.missing(recipe) if "encoder" in issue]


def test_stock_fedora_ffmpeg_encodes_h264_with_openh264_and_says_so():
    for profile in ("viewing-h264", "viewing-pal-50p", "viewing-compatible", "custom"):
        wanted = recipe_for(profile, TFF)
        recipe, notes = FEDORA.adapt(wanted)
        assert recipe.video.codec == "libopenh264" and recipe.profile == profile
        assert recipe.video.quality == wanted.video.quality + 4 and recipe.video.level == ""
        assert recipe.problems() == [] and encoder_issues(recipe) == []
        assert len(notes) == 1 and "OpenH264" in notes[0] and "bigger" in notes[0] and "RPM Fusion" in notes[0]
        assert any("OpenH264" in warning for warning in recipe.warnings())
        assert Recipe.from_json(recipe.to_json()) == recipe
        # With x264 installed nothing is changed.
        assert FULL.adapt(wanted) == (wanted, [])


def test_openh264_is_not_used_where_it_cannot_do_the_job():
    interlaced = replace(recipe_for("viewing-h264", TFF), deinterlace=Deinterlace(method="none"))
    deep = replace(interlaced, video=replace(recipe_for("viewing-h264", TFF).video, pix_fmt="yuv422p"))
    restored = Recipe(
        category="restored",
        source=TFF,
        video=VideoOutput(codec="libx264", quality=14),
        audio=AudioOutput(codec="flac"),
        container="mkv",
    )
    for recipe in (interlaced, deep, restored):
        assert FEDORA.adapt(recipe) == (recipe, [])
        (issue,) = encoder_issues(recipe)
        assert "x264" in issue and "sudo dnf swap ffmpeg-free ffmpeg --allowerasing" in issue
    # OpenH264 itself refuses interlaced and 4:2:2 work in plain words.
    forced = replace(interlaced, video=replace(interlaced.video, codec="libopenh264", quality=22, speed="standard"))
    assert any("interlaced" in problem.lower() for problem in forced.problems())


def test_h265_has_no_stand_in_and_the_message_says_how_to_get_it():
    recipe = recipe_for("viewing-h265", TFF)
    assert FEDORA.adapt(recipe) == (recipe, [])
    (issue,) = encoder_issues(recipe)
    assert "H.265" in issue and "RPM Fusion" in issue
    assert "H.264 (OpenH264)" in issue and "AV1 (SVT-AV1)" in issue


def test_ffmpeg_is_asked_once_and_again_only_when_it_changes(tmp_path, monkeypatch):
    programs = []
    for name in ("ffmpeg", "ffprobe"):
        program = tmp_path / name
        program.write_text("#!/bin/sh\n")
        program.chmod(0o755)
        programs.append(str(program))
    tools = Tools(*programs)
    calls = []

    def run(command):
        calls.append(command[-1])
        if broken:
            raise OSError("cannot run")
        return {"-version": "ffmpeg version 9.0.3\n", "-encoders": " V....D ffv1  FFV1\n", "-filters": ""}[command[-1]]

    broken = False
    monkeypatch.setattr(capabilities, "_run", run)
    capabilities.forget()
    first = capabilities.detect(tools)
    assert first.encoders == {"ffv1"} and len(calls) == 3
    assert capabilities.detect(tools) is first and len(calls) == 3
    # A replaced program is asked again; so is an explicit refresh.
    Path(programs[0]).write_text("#!/bin/sh\n# upgraded\n")
    capabilities.detect(tools)
    assert len(calls) == 6
    capabilities.detect(tools, refresh=True)
    assert len(calls) == 9
    # A failure is reported but never remembered.
    broken = True
    assert capabilities.detect(tools, refresh=True).error
    broken = False
    assert capabilities.detect(tools).encoders == {"ffv1"}
    capabilities.forget()
