"""Recipes, export profiles, colour and geometry (no FFmpeg needed)."""

from dataclasses import replace
from fractions import Fraction
import json

import pytest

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
