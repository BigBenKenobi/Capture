"""Video and audio restoration filter chains (no FFmpeg needed)."""

from dataclasses import replace
from fractions import Fraction

import pytest

from capture.conversion.colour import BT601_625, BT709, Geometry
from capture.restoration import audio as audio_module
from capture.restoration.analysis import clipping_report, parse_levels
from capture.restoration.audio import (
    AudioRestoration,
    AudioTiming,
    Channels,
    Hum,
    Limiter,
    Loudness,
    NoiseReduction,
    audio_chain,
    parse_loudness,
)
from capture.restoration.deinterlace import Deinterlace, ffmpeg_filter, qtgmc_script, qtgmc_status
from capture.restoration.presets import BUILT_IN, PresetStore
from capture.restoration.video import (
    FILTER_ORDER,
    ChromaShift,
    Denoise,
    Edges,
    Levels,
    Sharpen,
    VideoRestoration,
    chain_text,
    reset_filter,
    video_chain,
)

PAL = Geometry(720, 576, Fraction(16, 15))


def chain(restoration=None, deinterlace=None, order="tff", output=PAL, pix_fmt="yuv420p", colour=BT601_625, **more):
    return video_chain(
        restoration or VideoRestoration(),
        deinterlace or Deinterlace(),
        order,
        source=PAL,
        output=output,
        pix_fmt=pix_fmt,
        source_colour=BT601_625,
        output_colour=colour,
        **more,
    )


def test_neutral_settings_add_no_picture_processing():
    steps = chain()
    assert [step.stage for step in steps] == ["field-order", "deinterlace", "pixel-format", "aspect", "colour-tags"]
    assert chain_text(steps) == (
        "setfield=tff,bwdif=mode=send_field:parity=tff:deint=all,format=yuv420p,setsar=16/15,"
        "setparams=color_primaries=bt470bg:color_trc=smpte170m:colorspace=bt470bg:range=tv"
    )
    assert VideoRestoration().is_neutral() and AudioRestoration().is_neutral()
    assert audio_chain(AudioRestoration()) == []


def test_filters_always_run_in_the_documented_order():
    everything = VideoRestoration(
        crop=Edges(left=8, right=8),
        mask=Edges(bottom=8),
        chroma_shift=ChromaShift(-1, 0),
        denoise=Denoise(2, 3, 4, 5),
        levels=Levels(gamma=1.1, saturation=1.2),
        sharpen=Sharpen(0.4),
    )
    output = Geometry(1440, 1080, Fraction(1))
    steps = chain(everything, output=output, pix_fmt="yuv420p10le", colour=BT709)
    stages = [step.stage for step in steps]
    assert stages == sorted(stages, key=FILTER_ORDER.index)
    assert set(stages) == set(FILTER_ORDER)
    text = chain_text(steps)
    assert "crop=704:568:8:0" in text  # crop and masked lines leave together, before deinterlacing
    assert "pad=704:576:0:0:black" in text  # the mask comes back as a border
    assert text.index("bwdif") < text.index("hqdn3d") < text.index("unsharp") < text.index("lutyuv")
    assert text.index("format=yuv422p10le") < text.index("hqdn3d")  # denoise at the higher bit depth
    assert "scale=w=1440:h=1080" in text and text.endswith("range=tv")


def test_field_order_is_honoured_by_every_deinterlacer():
    for method in ("bwdif", "yadif", "w3fdif", "estdif"):
        for order in ("tff", "bff"):
            assert f"parity={order}" in ffmpeg_filter(Deinterlace(method=method), order)
    assert "send_frame" in ffmpeg_filter(Deinterlace(rate="single"), "bff")
    assert "mode=field" in ffmpeg_filter(Deinterlace(method="w3fdif", rate="double"), "tff")
    with pytest.raises(ValueError):
        ffmpeg_filter(Deinterlace(), "unknown")
    assert Deinterlace(method="warp").problems() and Deinterlace(rate="triple").problems()


def test_interlaced_output_filters_each_field_separately():
    kept = Deinterlace(method="none")
    text = chain_text(chain(VideoRestoration(denoise=Denoise(2, 2, 2, 2), sharpen=Sharpen(0.3)), kept, "bff"))
    assert text.startswith("setfield=bff,il=l=d:c=d,hqdn3d=2:2:2:2,unsharp")
    assert "il=l=i:c=i,scale=w=720:h=576:flags=lanczos+accurate_rnd+full_chroma_int:interl=1,format=yuv420p" in text
    assert "bwdif" not in text
    # 4:2:2 output needs no chroma resampling at all.
    assert "scale" not in chain_text(chain(None, kept, pix_fmt="yuv422p"))
    with pytest.raises(ValueError):
        chain(None, kept, output=Geometry(1440, 1080, Fraction(1)))
    # An unknown order is never labelled.
    assert "setfield" not in chain_text(chain(None, kept, "unknown", pix_fmt="yuv422p"))


def test_zero_strength_denoise_planes_pass_through():
    assert Denoise(0, 3, 0, 4).filter() == "hqdn3d=0.0001:3:0.0001:4"
    assert not Denoise().any()


def test_levels_build_one_lookup_table_only_for_what_changed():
    assert not Levels().any()
    luma = Levels(black=32, white=220, brightness=0.05, contrast=1.1, gamma=1.2).filter()
    assert luma.startswith("lutyuv=y='") and ":u=" not in luma
    assert "+16-32)/188" in luma and "0.833333" in luma
    chroma = Levels(saturation=1.3, temperature=0.5, tint=-0.25).filter()
    assert "y=" not in chroma and ":v='" in chroma
    assert Levels(temperature=1).chroma_offsets() == (-10, 10)
    for bad in (Levels(black=250, white=255), Levels(gamma=0), Levels(saturation=9), Levels(tint=2)):
        assert bad.problems()


def test_reset_puts_one_group_back_without_touching_the_rest():
    settings = VideoRestoration(denoise=Denoise(2, 2, 2, 2), sharpen=Sharpen(0.5))
    reset = reset_filter(settings, "denoise")
    assert reset.denoise == Denoise() and reset.sharpen == Sharpen(0.5)
    with pytest.raises(ValueError):
        reset_filter(settings, "everything")
    audio = AudioRestoration(hum=Hum(enabled=True), limiter=Limiter(enabled=True))
    assert audio_module.reset_filter(audio, "hum") == AudioRestoration(limiter=Limiter(enabled=True))


def test_qtgmc_is_optional_and_reports_plainly_when_missing():
    status = qtgmc_status("definitely-not-vspipe")
    assert not status.available and "optional" in status.detail
    assert Deinterlace(method="qtgmc").resolved(False).method == "bwdif"
    assert Deinterlace(method="qtgmc", fallback="yadif").resolved(False).method == "yadif"
    assert Deinterlace(method="qtgmc").resolved(True).method == "qtgmc"
    script = qtgmc_script(
        "/tapes/it's here/master.mkv", Deinterlace(method="qtgmc", rate="single"), "bff", start_frame=25, end_frame=75
    )
    compile(script, "qtgmc.vpy", "exec")  # valid Python, whatever the path contains
    assert "TFF=False" in script and "FPSDivisor=2" in script and "clip[25:75]" in script


def test_audio_chain_order_and_contents():
    everything = AudioRestoration(
        timing=AudioTiming(offset_ms=-40, drift_ms_per_hour=90),
        channels=Channels("left", left_gain_db=6),
        hum=Hum(enabled=True, harmonics=3, highpass_hz=30),
        noise=NoiseReduction(reduction_db=10),
        loudness=Loudness(enabled=True),
        limiter=Limiter(enabled=True, ceiling_db=-1),
    )
    names = [text.split("=")[0] for text in audio_chain(everything, delay_samples=1920)]
    assert names == [
        "aresample",
        "asetrate",
        "aresample",
        "adelay",
        "pan",
        "highpass",
        "bandreject",
        "bandreject",
        "bandreject",
        "afftdn",
        "loudnorm",
        "alimiter",
        "aresample",
    ]
    chain = audio_chain(everything, delay_samples=1920)
    assert "adelay=delays=1920S:all=1" in chain
    assert [text for text in chain if text.startswith("bandreject")][2].startswith("bandreject=f=150")
    assert "level=false" in chain[-2] and "limit=0.891251" in chain[-2]
    measuring = audio_chain(everything, delay_samples=1920, measure_loudness=True)
    assert measuring[-1].endswith("print_format=json") and not any("alimiter" in text for text in measuring)


def test_drift_correction_is_exact_to_microseconds_per_hour():
    assert AudioTiming().speed() == 1 and audio_module.drift_filters(AudioTiming().stages()) == []
    for drift in (90.0, -250.0, 1.0, -0.5, 9.0, 3599.5, -4000.0):
        timing = AudioTiming(drift_ms_per_hour=drift)
        error_ms_per_hour = abs(float(timing.speed() - 1 - Fraction(str(drift)) / 3_600_000)) * 3_600_000
        assert error_ms_per_hour < 0.01, drift
        filters = audio_module.drift_filters(timing.stages())
        assert filters[-1] == "aresample=48000:filter_size=64"
        realised = Fraction(1)
        for resample, relabel in zip(filters[0:-1:2], filters[1:-1:2], strict=True):
            intermediate, relabelled = int(resample.split("=")[1].split(":")[0]), int(relabel.split("=")[1])
            assert min(intermediate, relabelled) >= 48000
            realised *= Fraction(relabelled, intermediate)
        assert realised == timing.speed()


def test_channel_modes():
    assert Channels().any() is False
    assert Channels("mono-mix").filter() == "pan=stereo|c0=0.5*c0+0.5*c1|c1=0.5*c0+0.5*c1"
    assert Channels("right").filter() == "pan=stereo|c0=1*c1|c1=1*c1"
    assert Channels("swap").filter() == "pan=stereo|c0=1*c1|c1=1*c0"
    assert Channels("stereo", right_gain_db=-6).filter() == "pan=stereo|c0=1*c0|c1=0.501187*c1"
    assert Channels("surround").problems()


def test_loudness_measurement_is_parsed_and_reused():
    log = """[Parsed_loudnorm_0 @ 0x1] \n{\n\t"input_i" : "-27.61",\n\t"input_tp" : "-4.47",\n\t"input_lra" : "18.06",
\t"input_thresh" : "-39.20",\n\t"output_i" : "-16.58",\n\t"normalization_type" : "dynamic",\n\t"target_offset" : "0.58"\n}"""
    measured = parse_loudness(log)
    assert measured == {
        "input_i": -27.61,
        "input_tp": -4.47,
        "input_lra": 18.06,
        "input_thresh": -39.2,
        "target_offset": 0.58,
    }
    text = Loudness(enabled=True, measured=measured).filter()
    assert "measured_I=-27.61" in text and "linear=true" in text and "offset=0.58" in text
    with pytest.raises(ValueError, match="silent"):
        parse_loudness(log.replace("-27.61", "-inf"))
    with pytest.raises(ValueError):
        parse_loudness("no measurement here")
    assert Loudness(enabled=True, measured={"input_i": -20}).problems()


def test_clipping_is_detected_from_level_statistics():
    log = """[Parsed_astats_0 @ 0x1] Channel: 1
[Parsed_astats_0 @ 0x1] Peak level dB: 0.000000
[Parsed_astats_0 @ 0x1] RMS level dB: -6.5
[Parsed_astats_0 @ 0x1] Flat factor: 14.2
[Parsed_astats_0 @ 0x1] Peak count: 5120
[Parsed_astats_0 @ 0x1] Channel: 2
[Parsed_astats_0 @ 0x1] Peak level dB: -3.2
[Parsed_astats_0 @ 0x1] RMS level dB: -inf
[Parsed_astats_0 @ 0x1] Flat factor: 0.0
[Parsed_astats_0 @ 0x1] Peak count: 2
"""
    left, right = parse_levels(log)
    assert left.clipped and not right.clipped and right.rms_db == float("-inf")
    assert clipping_report([left, right]) == "Clipping detected on the left channel."
    assert "No clipping" in clipping_report([right])


def test_presets_save_reload_and_protect_built_ins(tmp_path):
    store = PresetStore(tmp_path / "presets")
    assert set(store.all()) == set(BUILT_IN) and BUILT_IN["Neutral"].video.is_neutral()
    for preset in BUILT_IN.values():
        assert preset.video.problems() == [] and preset.audio.problems() == []
    video = VideoRestoration(mask=Edges(bottom=12), levels=Levels(saturation=1.15))
    audio = AudioRestoration(noise=NoiseReduction(reduction_db=8))
    path = store.save("Grandad's tapes", video, audio, "Warm and soft")
    loaded = PresetStore(tmp_path / "presets").get("Grandad's tapes")
    assert (loaded.video, loaded.audio, loaded.description) == (video, audio, "Warm and soft")
    with pytest.raises(ValueError):
        store.save("Neutral", video, audio)
    with pytest.raises(ValueError):
        store.save("Broken", replace(video, levels=Levels(gamma=99)), audio)
    (tmp_path / "presets" / "junk.json").write_text("{oops")
    assert "Grandad's tapes" in store.all() and any("junk.json" in warning for warning in store.warnings)
    store.delete("Grandad's tapes")
    assert not path.exists()
    with pytest.raises(ValueError):
        store.delete("Neutral")
