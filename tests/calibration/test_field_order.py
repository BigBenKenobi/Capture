import subprocess

import pytest

np = pytest.importorskip("numpy")

from capture.calibration import field_order  # noqa: E402
from capture.calibration.field_order import FieldOrderAnalysis, analyse_frames, decide  # noqa: E402

HEIGHT, WIDTH = 96, 120


def picture(position, rng=None):
    """A textured background with a bright bar at a horizontal position."""
    image = np.full((HEIGHT, WIDTH), 60, dtype=np.float64)
    image += 20 * np.sin(np.arange(HEIGHT)[:, None] / 7.0)  # Vertical detail, so fields differ when still.
    left = int(position) % (WIDTH - 20)
    image[20:70, left : left + 20] = 220
    if rng is not None:
        image += rng.normal(0, 3, image.shape)
    return np.clip(image, 0, 255).astype(np.uint8)


def interlaced(order, frames=60, speed=3.0, noise=True):
    """Frames woven from two instants 1/50 s apart, in the given temporal order."""
    rng = np.random.default_rng(7) if noise else None
    result = []
    for number in range(frames):
        first, second = picture(2 * number * speed, rng), picture((2 * number + 1) * speed, rng)
        frame = np.empty_like(first)
        if order == "tff":
            frame[0::2], frame[1::2] = first[0::2], second[1::2]
        else:
            frame[1::2], frame[0::2] = first[1::2], second[0::2]
        result.append(frame)
    return result


@pytest.mark.parametrize("order", ["tff", "bff"])
def test_measures_the_order_fields_were_woven_in(order):
    analysis = analyse_frames(interlaced(order, frames=120))
    assert analysis.order == order
    assert analysis.confidence_label == "high"
    assert analysis.confidence >= 0.9
    assert (analysis.tff_votes, analysis.bff_votes)[order == "tff"] == 0
    assert analysis.to_dict()["schema"] == "capture.field-order-analysis"


def test_still_picture_stays_unknown():
    rng = np.random.default_rng(1)
    analysis = analyse_frames([picture(30, rng) for _ in range(80)])
    assert analysis.order == "unknown"
    assert analysis.confidence == 0
    assert "Not enough motion" in analysis.reason


def test_progressive_motion_stays_unknown():
    rng = np.random.default_rng(2)
    analysis = analyse_frames([picture(number * 6, rng) for number in range(80)])
    assert analysis.order == "unknown"
    assert "progressive" in analysis.reason


def test_too_little_motion_stays_unknown():
    frames = [picture(30)] * 40 + interlaced("tff", frames=10, noise=False) + [picture(30)] * 40
    analysis = analyse_frames(frames)
    assert analysis.order == "unknown"
    assert analysis.tff_votes > 0  # There was evidence, just not enough to decide.


def test_conflicting_evidence_stays_unknown():
    meter = field_order.FieldOrderMeter()
    for frame in interlaced("tff", frames=50):
        meter.feed(frame)
    meter.cut()
    for frame in interlaced("bff", frames=50):
        meter.feed(frame)
    analysis = meter.result()
    assert analysis.order == "unknown"
    assert "conflicts" in analysis.reason
    assert analysis.tff_votes >= 40 and analysis.bff_votes >= 40


def test_no_frames_is_unknown():
    assert analyse_frames([]).order == "unknown"


def test_field_helpers():
    frame = np.arange(8 * 4, dtype=np.uint8).reshape(8, 4)
    top, bottom = field_order.split_fields(frame)
    assert top[1, 0] == frame[2, 0] and bottom[1, 0] == frame[3, 0]
    assert field_order.field_image(frame, "bottom").shape == frame.shape
    steps = [(index, which) for index, which, _ in field_order.field_sequence([frame, frame], "bff")]
    assert steps == [(0, "bottom"), (0, "top"), (1, "bottom"), (1, "top")]
    with pytest.raises(ValueError):
        list(field_order.field_sequence([frame], "unknown"))


# Decisions ----------------------------------------------------------------------------------


def conclusive(order, label="high"):
    return FieldOrderAnalysis(order=order, confidence=0.95, confidence_label=label, reason="Measured.")


def test_tape_override_wins_and_flags_disagreement():
    decision = decide(conclusive("tff"), tape_override="bff", device_order="tff")
    assert (decision.order, decision.source, decision.needs_review) == ("bff", "tape_override", True)
    assert decision.recording_evidence == "tff"
    agreed = decide(conclusive("bff"), tape_override="bff")
    assert not agreed.needs_review


def test_conclusive_analysis_is_used_and_checked_against_the_device():
    assert decide(conclusive("bff"), device_order="bff").needs_review is False
    conflict = decide(conclusive("bff"), device_order="tff")
    assert (conflict.order, conflict.source, conflict.needs_review) == ("bff", "recording_analysis", True)
    assert decide(conclusive("bff", "low")).needs_review is True


def test_inconclusive_recording_never_inherits_silently():
    unknown = FieldOrderAnalysis(reason="Not enough motion.")
    nothing = decide(unknown)
    assert (nothing.order, nothing.source, nothing.needs_review) == ("unknown", "none", True)
    stand_in = decide(unknown, device_order="bff", device_confidence=0.9)
    assert (stand_in.order, stand_in.source) == ("bff", "device_profile")
    assert stand_in.needs_review, "a device default standing in for missing evidence must ask for review"
    assert stand_in.recording_evidence == "unknown"
    assert "stand-in" in stand_in.explanation
    assert decide(None).order == "unknown"
    assert decide(unknown, device_order="unknown").order == "unknown"
    with pytest.raises(ValueError):
        decide(unknown, tape_override="sideways")


# Files --------------------------------------------------------------------------------------


@pytest.mark.ffmpeg
@pytest.mark.parametrize(
    ("kind", "expected"), [("tff", "tff"), ("bff", "bff"), ("progressive", "unknown"), ("static", "unknown")]
)
def test_measures_generated_clips(clips, kind, expected):
    analysis = field_order.analyse_file(clips(kind, seconds=4), windows=2, window_seconds=1.5)
    assert analysis.order == expected
    assert len(analysis.windows) == 2
    assert sum(window["pairs"] for window in analysis.windows) == analysis.pairs


@pytest.mark.ffmpeg
def test_side_by_side_preview_runs_at_full_temporal_resolution(clips):
    clip = clips("bff", seconds=4)
    command = field_order.comparison_command(clip, start=1.0, seconds=1.0, panel_width=180, size=(360, 144))
    assert "-n" not in command and str(clip) == command[command.index("-i") + 1]
    # Judge on brightness alone: fast RGB conversion shares colour between neighbouring lines.
    graph = command.index("-vf") + 1
    assert command[graph].endswith("format=rgb24")
    command[graph] = command[graph].replace("format=rgb24", "format=gray")
    output = subprocess.run(command, capture_output=True, check=True).stdout
    frames = np.frombuffer(output, dtype=np.uint8).reshape(-1, 144, 360)
    assert len(frames) == 50, "one second of PAL gives 50 field-rate pictures"
    left, right = frames[:, :, :180], frames[:, :, 180:]

    def reversals(side):
        """How often the white box steps backwards. Correct field order moves it steadily;
        the wrong order steps it forward and back."""
        edge = np.argmax(side[:, 36] > 228, axis=1)  # Left edge of the box on one line.
        steps = np.diff(edge)
        return int((steps[np.abs(steps) < 40] < 0).sum())  # Ignore the wrap back to the left side.

    assert reversals(right) == 0, "the BFF side of a BFF clip must move steadily"
    assert reversals(left) >= 20, "the TFF side of a BFF clip must judder"
    slow = field_order.comparison_filter(slow_motion=4)
    assert slow.endswith("setpts=4*PTS")
    with pytest.raises(ValueError):
        field_order.comparison_filter(slow_motion=0)


@pytest.mark.ffmpeg
def test_review_clip_never_replaces_a_file(clips, tmp_path):
    target = tmp_path / "review-tff.mkv"
    command = field_order.review_clip_command(clips("tff", seconds=4), target, "tff", 0, 1)
    assert "-n" in command
    subprocess.run(command, check=True, capture_output=True)
    size = target.stat().st_size
    assert size > 0
    stamp = target.stat().st_mtime_ns
    again = subprocess.run(command, capture_output=True)
    assert b"already exists" in again.stderr
    assert (target.stat().st_size, target.stat().st_mtime_ns) == (size, stamp)
