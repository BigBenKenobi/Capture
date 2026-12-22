"""Audio restoration settings and the FFmpeg filter chain that applies them.

Like the video settings, every default is neutral: an untouched
:class:`AudioRestoration` adds no filter and the audio is passed on as
captured.  Timing correction is only ever applied to derived outputs; the
preservation master keeps its captured timing.

Sign convention for timing (shared with the calibration tools):

    offset = audio cue time - video cue time

A positive offset means the sound arrives late, so the correction moves the
audio earlier.  Positive drift means the sound falls further behind as the
tape plays, so the correction plays the audio very slightly faster.

Chain order: timing, channels, hum removal, noise reduction, loudness
normalisation, peak limiting, then a return to the output sample rate.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from fractions import Fraction

SAMPLE_RATE = 48000
CHANNEL_MODES = {
    "stereo": "Stereo (as recorded)",
    "mono-mix": "Mono (mix both channels)",
    "left": "Mono from the left channel",
    "right": "Mono from the right channel",
    "swap": "Stereo with channels swapped",
}
FILTER_ORDER = ("drift", "offset", "channels", "hum", "noise", "loudness", "limiter", "sample-rate")


def _n(value: float) -> str:
    return format(float(value), ".6g")


def _gain(decibels: float) -> float:
    return 10 ** (decibels / 20)


@dataclass(frozen=True)
class AudioTiming:
    offset_ms: float = 0.0
    drift_ms_per_hour: float = 0.0

    def any(self) -> bool:
        return bool(self.offset_ms or self.drift_ms_per_hour)

    def stages(self) -> list[Fraction]:
        """The drift correction as one or two exact sample-rate ratios.

        Each ratio is realised by resampling to one whole-number rate and
        relabelling the audio as another.  A single ratio cannot express a
        very small drift finely enough (whole-number rates near 384 kHz step
        in units of about 9 ms per hour), so small corrections use two
        ratios whose product lands within a few microseconds per hour.
        """
        if not self.drift_ms_per_hour:
            return []
        wanted = Fraction(1) + Fraction(str(self.drift_ms_per_hour)) / 3_600_000
        single = wanted.limit_denominator(384_000)
        if abs(single - wanted) * 3_600_000 <= Fraction(1, 100):
            return [single]
        first = Fraction(96_001, 96_000)
        steps = round(1 / (first / wanted - 1))
        return [first, Fraction(steps, steps + 1)]

    def speed(self) -> Fraction:
        """How much faster the audio plays to cancel the drift (1 = unchanged)."""
        speed = Fraction(1)
        for stage in self.stages():
            speed *= stage
        return speed

    def problems(self) -> list[str]:
        issues = []
        if abs(self.offset_ms) > 5000:
            issues.append("Audio offset must be within 5 seconds either way.")
        if abs(self.drift_ms_per_hour) > 5000:
            issues.append("Audio drift must be within 5 seconds per hour either way.")
        return issues


def drift_filters(stages: list[Fraction]) -> list[str]:
    """Play the audio faster or slower by pure resampling (pitch follows, inaudibly)."""
    filters = []
    for stage in stages:
        # Resample to one rate, relabel it as another.  Both stay at or above
        # 48 kHz so no audio bandwidth is lost.
        multiple = -(-SAMPLE_RATE // min(stage.numerator, stage.denominator))
        filters += [
            f"aresample={stage.denominator * multiple}:filter_size=64",
            f"asetrate={stage.numerator * multiple}",
        ]
    if filters:
        filters.append(f"aresample={SAMPLE_RATE}:filter_size=64")
    return filters


@dataclass(frozen=True)
class Channels:
    mode: str = "stereo"
    left_gain_db: float = 0.0
    right_gain_db: float = 0.0

    def any(self) -> bool:
        return self != Channels()

    def filter(self) -> str:
        left, right = _gain(self.left_gain_db), _gain(self.right_gain_db)
        if self.mode == "mono-mix":
            mix = f"{_n(left / 2)}*c0+{_n(right / 2)}*c1"
            return f"pan=stereo|c0={mix}|c1={mix}"
        if self.mode == "left":
            return f"pan=stereo|c0={_n(left)}*c0|c1={_n(left)}*c0"
        if self.mode == "right":
            return f"pan=stereo|c0={_n(right)}*c1|c1={_n(right)}*c1"
        if self.mode == "swap":
            return f"pan=stereo|c0={_n(right)}*c1|c1={_n(left)}*c0"
        return f"pan=stereo|c0={_n(left)}*c0|c1={_n(right)}*c1"

    def problems(self) -> list[str]:
        issues = []
        if self.mode not in CHANNEL_MODES:
            issues.append(f"Unknown channel mode {self.mode!r}.")
        if abs(self.left_gain_db) > 24 or abs(self.right_gain_db) > 24:
            issues.append("Channel gain must be within 24 dB either way.")
        return issues


@dataclass(frozen=True)
class Hum:
    """Remove mains hum: narrow notches at the mains frequency and its harmonics."""

    enabled: bool = False
    frequency: int = 50
    harmonics: int = 4
    q: float = 30.0
    highpass_hz: float = 0.0

    def any(self) -> bool:
        return self.enabled or bool(self.highpass_hz)

    def filters(self) -> list[str]:
        filters = []
        if self.highpass_hz:
            filters.append(f"highpass=f={_n(self.highpass_hz)}:poles=2")
        if self.enabled:
            filters += [
                f"bandreject=f={self.frequency * harmonic}:width_type=q:w={_n(self.q)}"
                for harmonic in range(1, self.harmonics + 1)
            ]
        return filters

    def problems(self) -> list[str]:
        issues = []
        if self.frequency not in (50, 60):
            issues.append("Hum frequency must be 50 or 60 Hz.")
        if not 1 <= self.harmonics <= 10:
            issues.append("Hum removal covers between 1 and 10 harmonics.")
        if not 5 <= self.q <= 100:
            issues.append("Hum notch sharpness (Q) must be between 5 and 100.")
        if not 0 <= self.highpass_hz <= 200:
            issues.append("The rumble filter must be between 0 and 200 Hz.")
        return issues


@dataclass(frozen=True)
class NoiseReduction:
    """Broadband hiss reduction.  ``reduction_db`` 0 is off; 6-12 is gentle."""

    reduction_db: float = 0.0
    floor_db: float = -50.0

    def any(self) -> bool:
        return bool(self.reduction_db)

    def filter(self) -> str:
        return f"afftdn=nr={_n(self.reduction_db)}:nf={_n(self.floor_db)}:tn=0"

    def problems(self) -> list[str]:
        issues = []
        if not 0 <= self.reduction_db <= 40:
            issues.append("Audio noise reduction must be between 0 and 40 dB.")
        if not -80 <= self.floor_db <= -20:
            issues.append("The audio noise floor must be between -80 and -20 dB.")
        return issues


LOUDNESS_KEYS = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")


@dataclass(frozen=True)
class Loudness:
    """EBU R128 loudness normalisation.

    The job runner measures the programme first and stores the measurement in
    ``measured``; with it the gain is applied linearly and the result is exactly
    reproducible.  Without a measurement FFmpeg falls back to its one-pass
    dynamic mode, which is only meant for previews.
    """

    enabled: bool = False
    target_lufs: float = -16.0
    true_peak_db: float = -1.5
    range_lu: float = 11.0
    measured: dict | None = field(default=None, metadata={"kind": "dict"})

    def any(self) -> bool:
        return self.enabled

    def filter(self, *, measure: bool = False) -> str:
        text = f"loudnorm=I={_n(self.target_lufs)}:TP={_n(self.true_peak_db)}:LRA={_n(self.range_lu)}"
        if measure:
            return text + ":print_format=json"
        if self.measured:
            m = self.measured
            text += (
                f":measured_I={_n(m['input_i'])}:measured_TP={_n(m['input_tp'])}"
                f":measured_LRA={_n(m['input_lra'])}:measured_thresh={_n(m['input_thresh'])}"
                f":offset={_n(m['target_offset'])}:linear=true"
            )
        return text

    def problems(self) -> list[str]:
        issues = []
        if not -40 <= self.target_lufs <= -8:
            issues.append("The loudness target must be between -40 and -8 LUFS.")
        if not -9 <= self.true_peak_db <= 0:
            issues.append("The true-peak ceiling must be between -9 and 0 dB.")
        if not 1 <= self.range_lu <= 50:
            issues.append("The loudness range must be between 1 and 50 LU.")
        if self.measured is not None and not all(
            isinstance(self.measured.get(key), (int, float)) for key in LOUDNESS_KEYS
        ):
            issues.append("The stored loudness measurement is incomplete.")
        return issues


def parse_loudness(log: str) -> dict:
    """Extract the measurement FFmpeg's loudnorm filter prints at the end of a measuring pass."""
    blocks = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", log, flags=re.S)
    if not blocks:
        raise ValueError("FFmpeg did not report a loudness measurement.")
    raw = json.loads(blocks[-1])
    measured = {}
    for key in LOUDNESS_KEYS:
        value = float(raw[key])
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("The audio is silent, so its loudness cannot be measured.")
        measured[key] = value
    return measured


@dataclass(frozen=True)
class Limiter:
    """Peak limiter: nothing in the output exceeds ``ceiling_db``."""

    enabled: bool = False
    ceiling_db: float = -1.0

    def any(self) -> bool:
        return self.enabled

    def filter(self) -> str:
        return f"alimiter=limit={_n(_gain(self.ceiling_db))}:level=false:attack=5:release=50:latency=true"

    def problems(self) -> list[str]:
        return [] if -12 <= self.ceiling_db <= 0 else ["The limiter ceiling must be between -12 and 0 dB."]


@dataclass(frozen=True)
class AudioRestoration:
    timing: AudioTiming = field(default_factory=AudioTiming)
    channels: Channels = field(default_factory=Channels)
    hum: Hum = field(default_factory=Hum)
    noise: NoiseReduction = field(default_factory=NoiseReduction)
    loudness: Loudness = field(default_factory=Loudness)
    limiter: Limiter = field(default_factory=Limiter)

    def is_neutral(self) -> bool:
        return self == AudioRestoration()

    def problems(self) -> list[str]:
        return (
            self.timing.problems()
            + self.channels.problems()
            + self.hum.problems()
            + self.noise.problems()
            + self.loudness.problems()
            + self.limiter.problems()
        )


RESETTABLE = ("timing", "channels", "hum", "noise", "loudness", "limiter")


def reset_filter(restoration: AudioRestoration, name: str) -> AudioRestoration:
    if name not in RESETTABLE:
        raise ValueError(f"Unknown filter group {name!r}.")
    from dataclasses import replace

    return replace(restoration, **{name: getattr(AudioRestoration(), name)})


def audio_chain(
    restoration: AudioRestoration, *, delay_samples: int = 0, upto: str | None = None, measure_loudness: bool = False
) -> list[str]:
    """The ordered audio filters.

    Moving audio *earlier* is done by the command builder, which starts
    reading the audio later in the file; ``delay_samples`` is the silence to
    insert when the audio must instead move later.  ``upto="loudness"`` stops
    just before loudness normalisation and ``measure_loudness`` ends the chain
    with the measuring form of the filter; both serve the measuring pass.
    """
    r = restoration
    filters = drift_filters(r.timing.stages())
    if delay_samples > 0:
        filters.append(f"adelay=delays={delay_samples}S:all=1")
    if r.channels.any():
        filters.append(r.channels.filter())
    filters += r.hum.filters()
    if r.noise.any():
        filters.append(r.noise.filter())
    if upto == "loudness" or measure_loudness:
        if measure_loudness:
            filters.append(r.loudness.filter(measure=True))
        return filters
    if r.loudness.any():
        filters.append(r.loudness.filter())
    if r.limiter.any():
        filters.append(r.limiter.filter())
    if r.loudness.any():
        # loudnorm can leave the stream at a higher sample rate.
        filters.append(f"aresample={SAMPLE_RATE}:filter_size=64")
    return filters
