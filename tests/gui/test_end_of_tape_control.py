"""End-of-tape controls: picture judgement, countdown, cancel, decision log and Record tab wiring.

Generated pictures only. Nothing here says anything about a real tape or the USB-Live2.
"""

import json

import pytest

from capture.calibration import end_of_tape
from capture.events import MONITOR_FILE, Timeline
from capture.ui.end_of_tape_control import EndOfTapeControl, picture_condition

WIDTH, HEIGHT = 320, 240


def solid(red, green, blue):
    return bytes([red, green, blue]) * (WIDTH * HEIGHT)


def picture():
    """A varied picture: a grey ramp with coloured bands."""
    rows = []
    for y in range(HEIGHT):
        for x in range(WIDTH):
            rows.append(bytes([(x * 255) // WIDTH, (y * 255) // HEIGHT, (x + y) % 256]))
    return b"".join(rows)


BLACK = solid(0, 0, 0)
BLUE = solid(0, 0, 235)
PICTURE = picture()


@pytest.fixture
def control(qapp, settings):
    widget = EndOfTapeControl(settings, (WIDTH, HEIGHT))
    widget.show()
    return widget


def run(control, frame, start, seconds):
    for second in range(start, start + seconds):
        control.feed_frame(frame)
        control.tick(float(second))
    return start + seconds


def test_picture_condition_tells_picture_black_and_blue_apart():
    assert picture_condition(PICTURE, WIDTH, HEIGHT) == end_of_tape.NORMAL
    assert picture_condition(BLACK, WIDTH, HEIGHT) == end_of_tape.BLANK
    assert picture_condition(BLUE, WIDTH, HEIGHT) == end_of_tape.BLUE
    assert picture_condition(b"short", WIDTH, HEIGHT) == end_of_tape.NORMAL


def test_tag_strip_at_the_bottom_is_not_judged():
    frame = bytearray(BLACK)
    frame[-WIDTH * 3 * 8 :] = bytes([255, 255, 255]) * (WIDTH * 8)
    assert picture_condition(bytes(frame), WIDTH, HEIGHT) == end_of_tape.BLANK


def test_default_is_monitor_only_and_never_stops(control):
    assert control.mode.currentData() == "monitor"
    stops = []
    control.stop_requested.connect(lambda: stops.append(1))
    control.start()
    now = run(control, PICTURE, 0, 5)
    run(control, BLACK, now, 600)
    assert not stops
    assert control.status.isVisible()
    assert not control.cancel.isVisible()
    assert not control.stopped()


def test_automatic_stop_counts_down_then_requests_one_stop(control):
    control.mode.setCurrentIndex(control.mode.findData("auto_stop"))
    control.after.setValue(1)
    stops = []
    control.stop_requested.connect(lambda: stops.append(1))
    control.start()
    assert not control.mode.isEnabled()
    now = run(control, PICTURE, 0, 5)
    now = run(control, BLACK, now, 70)
    assert control.cancel.isVisible() and not stops
    assert "stop" in control.status.text().lower()
    run(control, BLACK, now, 120)
    assert stops == [1]
    assert control.stopped()


def test_picture_returning_resets_the_countdown(control):
    control.mode.setCurrentIndex(control.mode.findData("auto_stop"))
    control.after.setValue(1)
    stops = []
    control.stop_requested.connect(lambda: stops.append(1))
    control.start()
    now = run(control, BLUE, 0, 80)
    assert control.cancel.isVisible()
    now = run(control, PICTURE, now, 30)
    assert not control.cancel.isVisible() and not control.status.isVisible()
    run(control, BLACK, now, 50)
    assert not stops


def test_cancel_keeps_recording_through_this_blank_stretch(control):
    control.mode.setCurrentIndex(control.mode.findData("auto_stop"))
    control.after.setValue(1)
    stops = []
    control.stop_requested.connect(lambda: stops.append(1))
    control.start()
    now = run(control, BLACK, 0, 80)
    control.cancel.click()
    assert not control.cancel.isVisible()
    run(control, BLACK, now, 600)
    assert not stops


def test_a_stalled_preview_is_not_treated_as_lost_signal(control):
    control.mode.setCurrentIndex(control.mode.findData("auto_stop"))
    control.after.setValue(1)
    stops = []
    control.stop_requested.connect(lambda: stops.append(1))
    control.start()
    run(control, PICTURE, 0, 3)
    for second in range(3, 600):
        control.tick(float(second))  # No new frames at all.
    assert not stops and not control.status.isVisible()


def test_decisions_are_saved_with_the_session_and_reach_the_timeline(control, tmp_path):
    session = tmp_path / "tape"
    session.mkdir()
    control.mode.setCurrentIndex(control.mode.findData("auto_stop"))
    control.after.setValue(1)
    control.start()
    now = run(control, PICTURE, 0, 10)
    run(control, BLACK, now, 200)
    path = control.finish(session)
    assert path is not None and path.name == MONITOR_FILE
    saved = json.loads(path.read_text())
    assert saved["end_of_tape"]["stopped"] is True
    assert saved["end_of_tape"]["decisions"]
    assert "timebase" not in saved  # Capture-clock times are approximate, never claimed exact.
    assert control.mode.isEnabled() and control.monitor is None
    timeline = Timeline(session, 210.0)
    assert len(timeline.monitored) == len(saved["events"]) > 0
    assert any(event in timeline.events() for event in timeline.monitored)


def test_finish_without_a_session_folder_writes_nothing(control, tmp_path):
    control.start()
    run(control, BLACK, 0, 5)
    assert control.finish(tmp_path / "missing") is None
    assert control.finish(None) is None


def test_choice_is_remembered(qapp, settings):
    first = EndOfTapeControl(settings, (WIDTH, HEIGHT))
    first.mode.setCurrentIndex(first.mode.findData("auto_stop"))
    first.after.setValue(5)
    second = EndOfTapeControl(settings, (WIDTH, HEIGHT))
    assert second.mode.currentData() == "auto_stop" and second.after.value() == 5


class FakeStop:
    def __init__(self):
        self.reasons = []

    def request(self, reason):
        self.reasons.append(reason)


class FakeRecorder:
    def __init__(self):
        self.stop = FakeStop()


def test_record_tab_stops_gracefully_when_the_monitor_asks(make_window):
    window = make_window()
    record = window.record
    assert record.end_of_tape.mode.currentData() == "monitor"
    record.end_of_tape.mode.setCurrentIndex(record.end_of_tape.mode.findData("auto_stop"))
    record.end_of_tape.after.setValue(1)
    record.recorder = FakeRecorder()
    recorder = record.recorder
    record.end_of_tape.start()
    record.set_state("recording")
    for second in range(0, 200):
        record.bridge.frame.emit(BLACK)
        record.show_status({"elapsed": float(second)})
        if recorder.stop.reasons:
            break
    assert recorder.stop.reasons == ["end of tape"]
    assert record.state == "stopping"
    record.show_status({"elapsed": 300.0})  # No further ticks or requests once stopping.
    assert recorder.stop.reasons == ["end of tape"]
    record.recorder = None
    record.end_of_tape.finish(None)
    record.set_state("idle")


def test_static_is_recognised_and_a_noisy_or_black_and_white_picture_is_not():
    import numpy as np

    random = np.random.default_rng(7)

    def grey(luma):
        return np.repeat(np.clip(luma, 0, 255).astype(np.uint8)[..., None], 3, axis=2).tobytes()

    def static():
        return random.normal(110, 45, (HEIGHT, WIDTH))

    def soften(noise):  # What a preview scaler does to static: neighbours share some of their value.
        return (noise + np.roll(noise, 1, axis=1) * 0.5 + np.roll(noise, 1, axis=0) * 0.5) / 2

    first = grey(static())
    assert picture_condition(first, WIDTH, HEIGHT) == end_of_tape.NORMAL, "one frame alone cannot be called static"
    assert picture_condition(grey(static()), WIDTH, HEIGHT, previous=first) == end_of_tape.SNOW
    assert picture_condition(grey(soften(static())), WIDTH, HEIGHT, previous=grey(soften(static()))) == end_of_tape.SNOW
    assert picture_condition(first, WIDTH, HEIGHT, previous=first) == end_of_tape.NORMAL, "a frozen frame is not static"
    # A black-and-white scene, clean and through very heavy tape noise, is still a picture.
    across, down = np.meshgrid(np.arange(WIDTH), np.arange(HEIGHT))
    scene = 120 + 80 * np.sin(across / 23.0) * np.cos(down / 17.0)
    assert picture_condition(grey(scene), WIDTH, HEIGHT, previous=grey(scene + 1)) == end_of_tape.NORMAL
    noisy = [grey(scene + random.normal(0, 25, scene.shape)) for _ in range(2)]
    assert picture_condition(noisy[1], WIDTH, HEIGHT, previous=noisy[0]) == end_of_tape.NORMAL
    assert picture_condition(PICTURE, WIDTH, HEIGHT, previous=first) == end_of_tape.NORMAL


def test_sustained_static_is_reported_as_a_possible_end_of_tape(control):
    import numpy as np

    random = np.random.default_rng(3)

    def static():
        luma = np.clip(random.normal(110, 45, (HEIGHT, WIDTH)), 0, 255).astype(np.uint8)
        return np.repeat(luma[..., None], 3, axis=2).tobytes()

    control.start()
    second = run(control, PICTURE, 0, 30)
    for moment in range(second, second + 400):
        control.feed_frame(static())
        control.tick(float(moment))
    assert control.condition == end_of_tape.SNOW
    assert "static" in control.monitor.decisions[-1]["message"]
