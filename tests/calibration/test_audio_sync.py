import subprocess

import pytest

np = pytest.importorskip("numpy")

from capture.calibration import audio_sync, media  # noqa: E402
from capture.calibration.audio_sync import CuePair, SyncCorrection, SyncTolerance, measure  # noqa: E402


def pairs(offsets_ms, spacing=2.0, start=1.0):
    return [CuePair(start + n * spacing, start + n * spacing + offset / 1000.0) for n, offset in enumerate(offsets_ms)]


def test_sign_convention_positive_is_late_audio():
    late = CuePair(video_time=10.0, audio_time=10.12)
    assert late.offset_ms == pytest.approx(120.0)
    assert CuePair(10.0, 9.95).offset_ms == pytest.approx(-50.0)
    result = measure(pairs([120.0] * 8), duration=20)
    assert result.offset_ms == pytest.approx(120.0)
    assert "late" in result.explanation
    assert "positive means late audio" in result.to_dict()["sign_convention"]


def test_constant_offset_inside_tolerance_is_verified():
    result = measure(pairs([20.0] * 10), duration=20)
    assert (result.condition, result.verdict, result.confidence_label) == ("constant", "verified", "high")
    assert result.drift_ppm == pytest.approx(0.0)
    assert result.discontinuities == []


def test_tolerance_is_asymmetric_and_configurable():
    assert measure(pairs([55.0] * 10), duration=20).verdict == "verified"
    assert measure(pairs([-55.0] * 10), duration=20).verdict == "correction_required"
    strict = SyncTolerance(early_ms=10, late_ms=10, source="test")
    result = measure(pairs([20.0] * 10), duration=20, tolerance=strict)
    assert result.verdict == "correction_required"
    assert result.to_dict()["tolerance"]["source"] == "test"


def test_drift_is_measured_separately_from_offset():
    # 30 ms late at the start, sliding 50 ppm: 180 ms per hour.
    times = np.linspace(5, 3595, 60)
    result = measure([CuePair(t, t + 0.030 + t * 50e-6) for t in times], duration=3600)
    assert result.condition == "drift"
    assert result.offset_ms == pytest.approx(30.0, abs=0.5)
    assert result.drift_ppm == pytest.approx(50.0, abs=0.5)
    assert result.drift_ms_per_hour == pytest.approx(180.0, abs=2)
    assert result.offset_end_ms == pytest.approx(210.0, abs=2)
    assert result.verdict == "correction_required"
    assert result.discontinuities == []


def test_drift_survives_frame_quantised_cues_and_a_stray_pair():
    rng = np.random.default_rng(3)
    times = np.linspace(5, 3595, 90)
    offsets = 10 + times * 0.020 + rng.uniform(-20, 20, len(times))  # 20 ppm is 0.02 ms a second.
    offsets[40] += 400  # One mismatched clap.
    result = measure([CuePair(t, t + o / 1000) for t, o in zip(times, offsets, strict=True)], 3600, None, 40.0)
    assert result.condition == "drift"
    assert result.drift_ppm == pytest.approx(20.0, abs=6)
    assert result.discontinuities == []


def test_small_drift_counts_as_constant():
    times = np.linspace(5, 595, 30)
    result = measure([CuePair(t, t + 0.010 + t * 5e-6) for t in times], duration=600)  # 3 ms over ten minutes.
    assert result.condition == "constant"
    assert result.drift_ppm == pytest.approx(5.0, abs=0.5)


def test_sudden_jump_is_a_discontinuity_not_drift():
    result = measure(pairs([10.0] * 10 + [90.0] * 10), duration=40)
    assert result.condition == "discontinuous"
    assert result.verdict == "correction_required"
    (jump,) = result.discontinuities
    assert jump["jump_ms"] == pytest.approx(80.0)
    assert jump["after_seconds"] < jump["before_seconds"]
    with pytest.raises(ValueError):
        SyncCorrection.from_measurement(result)


def test_jump_is_found_on_top_of_drift():
    times = np.linspace(5, 1795, 60)
    offsets = [0.02 + t * 40e-6 + (0.06 if t > 900 else 0.0) for t in times]
    result = measure([CuePair(t, t + o) for t, o in zip(times, offsets, strict=True)], duration=1800)
    assert result.condition == "discontinuous"
    assert result.discontinuities[0]["jump_ms"] == pytest.approx(60.0, abs=3)


def test_distant_windows_with_drift_are_not_mistaken_for_jumps():
    found = []
    for label, base in (("beginning", 0), ("middle", 1770), ("end", 3540)):
        for n in range(6):
            t = base + 5 + 10 * n
            found.append(CuePair(t, t - 0.070 - t * 150e-6, window=label))
    result = measure(found, duration=3600)
    assert result.condition == "drift"
    assert result.drift_ppm == pytest.approx(-150.0, abs=1)
    assert [w["window"] for w in result.windows] == ["beginning", "middle", "end"]
    assert result.windows[0]["median_offset_ms"] > result.windows[2]["median_offset_ms"]


def test_too_little_evidence_stays_unverified():
    assert measure([]).verdict == "unverified"
    assert measure([]).condition == "unknown"
    two = measure(pairs([5.0, 5.0]), duration=3600)
    assert two.verdict == "unverified" and "At least three" in two.explanation
    # Plenty of cues, but all in the first minute of a three-hour tape: drift is unknown.
    start_only = measure(pairs([5.0] * 20, spacing=3.0), duration=3 * 3600, video_resolution_ms=40.0)
    assert start_only.verdict == "unverified"
    assert "beginning and the end" in start_only.explanation
    assert start_only.confidence_label != "high"
    unmatched = measure([], unpaired_video=4, unpaired_audio=3)
    assert "none could be matched" in unmatched.explanation


def test_scattered_cues_lower_confidence():
    rng = np.random.default_rng(5)
    noisy = measure(pairs(list(rng.normal(0, 45, 12))), duration=24)
    clean = measure(pairs([0.0] * 12), duration=24)
    assert noisy.confidence < clean.confidence
    assert noisy.offset_uncertainty_ms > 10


def test_manual_pairs():
    result = audio_sync.measure_manual([(10.0, 10.1), (900.0, 900.1), (1790.0, 1790.1)], duration=1800)
    assert result.offset_ms == pytest.approx(100.0)
    assert {pair.source for pair in result.pairs} == {"manual"}
    assert result.verdict == "correction_required"


# Cue detection ------------------------------------------------------------------------------


def test_video_cues_need_a_clear_flash():
    times = [n / 25 for n in range(100)]
    levels = [16.0] * 100
    for n in (25, 26, 75):
        levels[n] = 230.0
    assert audio_sync.detect_video_cues(times, levels) == [1.0, 3.0]
    ordinary = list(60 + 8 * np.sin(np.arange(100) / 5))
    assert audio_sync.detect_video_cues(times, ordinary) == []
    assert audio_sync.detect_video_cues([0.0, 0.04], [10, 240]) == []


def test_audio_cues_are_found_to_the_sample_and_ignore_hiss():
    rate = 48000
    rng = np.random.default_rng(11)
    samples = rng.normal(0, 60, (rate * 4, 2)).astype(np.int16)
    for onset in (48000, 120001):
        samples[onset : onset + 300] = 20000
    cues = audio_sync.detect_audio_cues(samples, rate, origin=10.0)
    assert cues == pytest.approx([11.0, 10.0 + 120001 / rate], abs=1 / rate)
    hiss = rng.normal(0, 400, (rate, 2)).astype(np.int16)
    assert audio_sync.detect_audio_cues(hiss, rate) == []
    assert audio_sync.detect_audio_cues(np.zeros((0, 2), dtype=np.int16), rate) == []


def test_pairing_does_not_confuse_neighbouring_claps():
    video = [1.0, 3.0, 5.0, 7.0]
    audio = [1.3, 3.3, 5.3, 6.1, 7.3]
    found, lone_video, lone_audio = audio_sync.pair_cues(video, audio)
    assert [round(pair.offset_ms) for pair in found] == [300, 300, 300, 300]
    assert (lone_video, lone_audio) == (0, 1)
    found, lone_video, _ = audio_sync.pair_cues([1.0, 3.0], [2.0])  # Too far from either flash.
    assert found == [] and lone_video == 2


# Correction ---------------------------------------------------------------------------------


def test_correction_filters():
    assert SyncCorrection().audio_filters() == []
    assert SyncCorrection().is_identity
    late = SyncCorrection(offset_ms=120.0)
    assert late.audio_filters() == ["atrim=start=0.120000", "asetpts=PTS-STARTPTS"]
    assert "earlier" in late.describe() and "Derived copy only" in late.describe()
    assert SyncCorrection(offset_ms=-80.0).audio_filters() == ["adelay=80.000:all=1"]
    middle, played = audio_sync.rate_ratio(1 + 37e-6)
    assert played / middle == pytest.approx(1 + 37e-6, abs=3e-6)
    assert SyncCorrection(rate_ppm=37.0).audio_filters() == [
        f"aresample={middle}",
        f"asetrate={played}",
        "aresample=48000",
    ]


def test_correction_only_includes_rate_when_drift_was_established():
    steady = measure(pairs([120.0] * 10), duration=20)
    assert SyncCorrection.from_measurement(steady) == SyncCorrection(120.0, 0.0)
    with pytest.raises(ValueError):
        SyncCorrection.from_measurement(measure([]))


# Files --------------------------------------------------------------------------------------


@pytest.mark.ffmpeg
@pytest.mark.parametrize("offset", [0.0, 120.0, -80.0])
def test_measures_constant_offset_in_a_flash_and_click_clip(clips, offset):
    result = audio_sync.measure_file(clips("flash", seconds=20, offset_ms=offset), windows=0)
    assert result.pair_count == 10
    assert result.condition == "constant"
    assert result.offset_ms == pytest.approx(offset, abs=0.5)
    assert result.verdict == ("verified" if -40 <= offset <= 60 else "correction_required")
    assert result.video_resolution_ms == pytest.approx(40.0)


@pytest.mark.ffmpeg
def test_measures_drift_from_beginning_middle_and_end(clips):
    clip = clips("flash", seconds=120, interval=4.0, offset_ms=20.0, drift_ppm=400.0)
    result = audio_sync.measure_file(clip, windows=3, window_seconds=24)
    assert [window["window"] for window in result.windows] == ["beginning", "middle", "end"]
    assert result.condition == "drift"
    assert result.offset_ms == pytest.approx(20.0, abs=1.0)
    assert result.drift_ppm == pytest.approx(400.0, abs=10)


@pytest.mark.ffmpeg
def test_detects_a_jump_in_a_clip(clips):
    result = audio_sync.measure_file(clips("flash", seconds=40, jump_ms=80.0, jump_at=20.5), windows=0)
    assert result.condition == "discontinuous"
    assert result.discontinuities[0]["jump_ms"] == pytest.approx(80.0, abs=1)


@pytest.mark.ffmpeg
def test_clip_without_cues_is_unverified(clips):
    result = audio_sync.measure_file(clips("static", seconds=4), windows=0)
    assert (result.pair_count, result.verdict, result.condition) == (0, "unverified", "unknown")


@pytest.mark.ffmpeg
def test_field_timing_halves_the_video_resolution(clips):
    result = audio_sync.measure_file(clips("flash", seconds=20, offset_ms=30.0), windows=0, field_order="tff")
    assert result.video_resolution_ms == pytest.approx(20.0)
    assert result.offset_ms == pytest.approx(30.0, abs=0.5)


@pytest.mark.ffmpeg
def test_correction_fixes_a_derived_copy_and_leaves_the_master_alone(clips, tmp_path):
    master = clips("flash", seconds=120, interval=4.0, offset_ms=95.0, drift_ppm=400.0)
    before = master.read_bytes()
    measured = audio_sync.measure_file(master, windows=3, window_seconds=24)
    correction = SyncCorrection.from_measurement(measured)
    assert correction.rate_ppm == pytest.approx(400.0, abs=10)
    copy = tmp_path / "viewing-copy.mkv"
    subprocess.run(
        [media.FFMPEG, "-v", "error", "-nostdin", "-n", "-i", str(master), "-c:v", "copy",
         "-af", ",".join(correction.audio_filters()), "-c:a", "pcm_s16le", str(copy)],
        check=True,
    )  # fmt: skip
    after = audio_sync.measure_file(copy, windows=3, window_seconds=24)
    assert after.verdict == "verified"
    assert abs(after.offset_ms) < 2 and abs(after.offset_end_ms) < 2
    assert master.read_bytes() == before


@pytest.mark.ffmpeg
def test_window_times_are_exact_on_the_master_timeline(clips):
    """A flash at a known frame and its click are found at the right absolute times in any window."""
    clip = clips("flash", seconds=20, offset_ms=120.0)
    found, video, audio, _ = audio_sync.find_cues(clip, start=6.3, seconds=5.0)
    assert video == pytest.approx([7.0, 9.0, 11.0])
    assert audio == pytest.approx([7.12, 9.12, 11.12], abs=0.0005)
    assert len(found) == 3


def test_waveform_peaks():
    samples = np.zeros((1000, 2), dtype=np.int16)
    samples[250:260] = 16384
    samples[750:760] = -32768
    peaks = media.waveform(samples, 4)
    assert peaks.shape == (4, 2)
    assert peaks[1, 1] == pytest.approx(0.5) and peaks[3, 0] == pytest.approx(-1.0)
    assert peaks[0].tolist() == [0.0, 0.0]
    assert media.waveform(np.zeros((0, 2), dtype=np.int16), 10).shape == (1, 2)
