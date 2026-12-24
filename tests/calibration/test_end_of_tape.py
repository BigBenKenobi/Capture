import pytest

from capture.calibration.end_of_tape import (
    BLANK,
    BLUE,
    NO_SIGNAL,
    NORMAL,
    EndOfTapeMonitor,
    EndOfTapeSettings,
    classify_picture,
)
from capture.events import QualityEvent


def run(monitor, script, step=1.0, start=0.0):
    """Feed ``(seconds, condition)`` stretches; return every status with its time."""
    elapsed, seen = start, []
    for seconds, condition in script:
        end = elapsed + seconds
        while elapsed < end:
            elapsed += step
            seen.append((elapsed, monitor.update(elapsed, condition)))
    return seen


def decisions(monitor):
    return [entry["decision"] for entry in monitor.decisions]


def test_default_mode_only_monitors():
    monitor = EndOfTapeMonitor()
    assert monitor.settings.mode == "monitor"
    seen = run(monitor, [(60, NORMAL), (1800, BLANK)])
    assert not any(status.stop_requested for _, status in seen)
    assert not monitor.stopped
    assert seen[-1][1].state == "suspected"
    assert "Recording continues" in seen[-1][1].message
    assert decisions(monitor) == ["started", "suspected"]
    assert not monitor.cancel(), "there is no automatic stop to cancel in monitor mode"


def test_a_gap_between_recordings_is_not_the_end_of_the_tape():
    monitor = EndOfTapeMonitor(EndOfTapeSettings(mode="auto_stop", detect_after_seconds=120, stop_delay_seconds=60))
    seen = run(monitor, [(300, NORMAL), (150, BLANK), (300, NORMAL)])
    assert not any(status.stop_requested for _, status in seen)
    assert decisions(monitor) == ["started", "suspected", "resumed"]
    assert "gap, not the end of the tape" in monitor.decisions[-1]["message"]
    assert seen[-1][1].state == "watching"


def test_short_blank_stretches_are_never_reported():
    monitor = EndOfTapeMonitor(EndOfTapeSettings(mode="auto_stop"))
    seen = run(monitor, [(10, NORMAL), (30, BLANK), (10, NORMAL), (30, BLUE), (10, NORMAL)])
    assert decisions(monitor) == ["started"]
    assert {status.state for _, status in seen} == {"watching", "waiting"}


def test_automatic_stop_counts_down_then_asks_once():
    settings = EndOfTapeSettings(mode="auto_stop", detect_after_seconds=120, stop_delay_seconds=60)
    monitor = EndOfTapeMonitor(settings)
    seen = run(monitor, [(100, NORMAL), (400, BLUE)])
    countdown = [(time, status.countdown_seconds) for time, status in seen if status.state == "countdown"]
    assert countdown[0] == (221.0, 60.0) and countdown[-1] == (280.0, 1.0)
    stops = [time for time, status in seen if status.stop_requested]
    assert stops == [281.0], "the stop is requested exactly once"
    assert monitor.stopped
    assert decisions(monitor) == ["started", "suspected", "stop"]
    assert "stays in the master" in monitor.decisions[-1]["message"]
    assert monitor.decisions[-1]["condition_started_seconds"] == 101.0


def test_picture_returning_during_the_countdown_cancels_it():
    monitor = EndOfTapeMonitor(EndOfTapeSettings(mode="auto_stop", detect_after_seconds=60, stop_delay_seconds=60))
    seen = run(monitor, [(10, NORMAL), (90, NO_SIGNAL), (500, NORMAL)])
    assert any(status.state == "countdown" for _, status in seen)
    assert not monitor.stopped and decisions(monitor)[-1] == "resumed"


def test_operator_can_cancel_and_a_later_stretch_counts_again():
    monitor = EndOfTapeMonitor(EndOfTapeSettings(mode="auto_stop", detect_after_seconds=60, stop_delay_seconds=60))
    run(monitor, [(10, NORMAL), (80, BLANK)])
    assert monitor.cancel()
    assert not monitor.cancel(), "already cancelled"
    seen = run(monitor, [(600, BLANK)], start=90.0)
    assert not monitor.stopped and {status.state for _, status in seen} == {"suspected"}
    # The picture comes back, then a new blank stretch starts: the stop is armed again.
    later = EndOfTapeMonitor(EndOfTapeSettings(mode="auto_stop", detect_after_seconds=60, stop_delay_seconds=60))
    run(later, [(80, BLANK)])
    later.cancel()
    elapsed = 80.0
    for seconds, condition in [(30, NORMAL), (200, BLANK)]:
        for _ in range(seconds):
            elapsed += 1
            later.update(elapsed, condition)
    assert later.stopped
    assert decisions(later) == ["started", "suspected", "cancelled", "resumed", "suspected", "stop"]


def test_brief_flicker_does_not_restart_the_wait():
    settings = EndOfTapeSettings(mode="monitor", detect_after_seconds=60, tolerate_gap_seconds=2)
    monitor = EndOfTapeMonitor(settings)
    run(monitor, [(40, BLANK), (1, NORMAL), (40, BLUE)])  # One second of noise, and black turns to blue.
    assert decisions(monitor) == ["started", "suspected"]
    assert monitor.decisions[-1]["condition_started_seconds"] == 1.0


def test_fixed_duration_stops_on_time_whatever_the_picture_shows():
    monitor = EndOfTapeMonitor(EndOfTapeSettings(mode="fixed_duration", fixed_duration_seconds=180))
    seen = run(monitor, [(100, NORMAL), (200, BLANK)])
    assert [time for time, status in seen if status.stop_requested] == [180.0]
    assert seen[0][1].countdown_seconds == 179.0
    assert monitor.decisions[-1]["reason"] == "fixed_duration"
    after = monitor.update(500, NORMAL)
    assert after.state == "stopping" and not after.stop_requested


def test_invalid_settings_are_explained():
    assert EndOfTapeSettings().problems() == []
    assert EndOfTapeSettings(mode="fixed_duration").problems()
    assert EndOfTapeSettings(mode="guess").problems()
    assert EndOfTapeSettings(detect_after_seconds=1).problems()
    assert EndOfTapeSettings(stop_delay_seconds=0).problems()
    with pytest.raises(ValueError):
        EndOfTapeMonitor(EndOfTapeSettings(mode="fixed_duration"))


def test_decisions_become_timeline_events_and_a_log():
    monitor = EndOfTapeMonitor(EndOfTapeSettings(mode="auto_stop", detect_after_seconds=60, stop_delay_seconds=30))
    run(monitor, [(10, NORMAL), (200, BLANK)])
    events = monitor.events()
    assert [event.kind for event in events] == ["end_of_tape", "end_of_tape"]
    assert [event.detail["decision"] for event in events] == ["suspected", "stop"]
    assert events[0].certainty == "suspected" and events[0].start == 71.0
    log = monitor.to_dict()
    assert log["schema"] == "capture.end-of-tape-log" and log["stopped"] is True
    assert log["decisions"][0]["settings"]["mode"] == "auto_stop"


def test_live_signal_events_drive_the_monitor():
    monitor = EndOfTapeMonitor(EndOfTapeSettings(mode="auto_stop", detect_after_seconds=60, stop_delay_seconds=30))
    loss = QualityEvent(kind="signal_loss", start=20.0, end=None, severity="severe")
    assert monitor.feed_event(loss, 10.0).condition == NORMAL, "the event has not started yet"
    status = None
    for second in range(20, 120):
        status = monitor.feed_event(loss, float(second))
    assert status.state == "stopping" and monitor.stopped
    quiet = EndOfTapeMonitor()
    clipping = QualityEvent(kind="audio_clipping", start=0.0, end=None)
    assert quiet.feed_event(clipping, 500.0).state == "watching", "audio events say nothing about the tape ending"
    ended = QualityEvent(kind="blank_video", start=0.0, end=5.0)
    assert quiet.feed_event(ended, 30.0).condition == NORMAL


def test_picture_classification_does_not_call_dark_scenes_blank():
    assert classify_picture(16, 128, 128, 0.5) == BLANK
    assert classify_picture(41, 240, 110, 1.0) == BLUE  # Full-strength VCR blue.
    assert classify_picture(60, 190, 115, 2.0, 2.0) == BLUE  # A paler deck blue.
    assert classify_picture(25, 128, 128, 14.0) == NORMAL, "a dark scene with detail is a picture"
    assert classify_picture(120, 128, 128, 1.0) == NORMAL, "a flat grey card is not black"
    assert classify_picture(60, 170, 120, 25.0, 12.0) == NORMAL, "a blue sky with clouds is a picture"
    assert classify_picture(16, 128, 128, 2.0, 20.0) == NORMAL


def test_static_needs_noise_without_structure_or_colour():
    from capture.calibration.end_of_tape import SNOW

    assert classify_picture(110, 128, 128, 45.0, 3.0, roughness=1.1) == SNOW
    assert classify_picture(110, 128, 128, 45.0, 3.0, roughness=0.3) == NORMAL, "a picture has structure"
    assert classify_picture(110, 128, 128, 45.0, 3.0) == NORMAL, "not measured means not static"
    assert classify_picture(110, 128, 128, 8.0, 3.0, roughness=1.1) == NORMAL, "faint grain on a flat picture"
    assert classify_picture(110, 160, 128, 45.0, 3.0, roughness=1.1) == NORMAL, "a colour cast is not static"
