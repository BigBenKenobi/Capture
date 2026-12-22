"""Signal loss, low disk space and interruptions are announced once, when they begin."""

from types import SimpleNamespace

from capture.notifications import Event, Notifier, RecordingWatch


def watch():
    now = [0.0]
    notifier = Notifier(backends=[], clock=lambda: now[0])
    recording = RecordingWatch(notifier)
    recording.reset("Tape-001")
    return recording, notifier, now


def snapshot(disk=None, events=(), connected=True):
    return SimpleNamespace(disk_level=disk, active_signal_events=list(events), device_connected=connected)


def sent(notifier):
    return [(note.event, note.detail) for note in notifier.history]


def test_low_disk_space_is_announced_once_and_again_when_it_gets_worse():
    recording, notifier, now = watch()
    recording.health(snapshot())
    for _ in range(20):
        recording.health(snapshot("warning"))
    assert [event for event, _ in sent(notifier)] == [Event.LOW_DISK_SPACE]
    now[0] += 10  # well inside the repeat interval
    recording.health(snapshot("critical"))
    recording.health(snapshot("stop"))
    recording.health(snapshot("stop"))
    events = sent(notifier)
    assert [event for event, _ in events] == [Event.LOW_DISK_SPACE] * 3
    assert "being stopped" in events[-1][1]
    assert notifier.history[0].tape == "Tape-001" and notifier.history[0].critical


def test_signal_loss_is_announced_when_it_begins_not_for_dark_or_quiet_tape():
    recording, notifier, _ = watch()
    quiet = [{"kind": "blank_video", "message": "dark"}, {"kind": "audio_silence", "message": "quiet"}]
    recording.health(snapshot(events=quiet))
    assert sent(notifier) == []
    lost = {"kind": "signal_loss", "message": "Picture and sound both look lost."}
    for _ in range(10):
        recording.health(snapshot(events=[*quiet, lost]))
    assert sent(notifier) == [(Event.SIGNAL_LOSS, "Picture and sound both look lost.")]


def test_a_second_loss_after_the_signal_returned_is_announced_at_once():
    recording, notifier, now = watch()
    lost = {"kind": "blue_screen", "message": "blue"}
    recording.health(snapshot(events=[lost]))
    recording.health(snapshot())
    now[0] += 5
    recording.health(snapshot(events=[lost]))
    assert len(sent(notifier)) == 2


def test_an_unplugged_device_is_announced_once():
    recording, notifier, _ = watch()
    recording.health(snapshot(connected=None))  # not known yet
    recording.health(snapshot(connected=False))
    recording.health(snapshot(connected=False))
    assert len(sent(notifier)) == 1 and "USB" in sent(notifier)[0][1]


def test_the_end_of_a_recording_says_whether_it_was_interrupted():
    recording, notifier, _ = watch()
    recording.finished(False, True)
    recording.finished(True, True, tape="Tape-002", detail="The capture device was unplugged.")
    recording.finished(False, None, tape="Tape-003")  # checks still running
    assert [(note.event, note.tape) for note in notifier.history] == [
        (Event.RECORDING_COMPLETED, "Tape-001"),
        (Event.VERIFICATION_COMPLETED, "Tape-001"),
        (Event.RECORDING_INTERRUPTED, "Tape-002"),
        (Event.VERIFICATION_COMPLETED, "Tape-002"),
        (Event.RECORDING_COMPLETED, "Tape-003"),
    ]
    assert "unplugged" in notifier.history[2].body


def test_a_broken_snapshot_never_raises():
    recording, notifier, _ = watch()
    recording.health(SimpleNamespace(disk_level="warning", active_signal_events=[{"kind": ["unhashable"]}]))
    recording.health(None)
    recording.health({"disk_level": "critical", "active_signal_events": None})
    assert [event for event, _ in sent(notifier)] == [Event.LOW_DISK_SPACE, Event.LOW_DISK_SPACE]
    assert notifier.last_errors
