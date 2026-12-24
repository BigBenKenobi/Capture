import pytest

from capture.notifications import notifier as N
from capture.notifications.notifier import Event, NotificationSettings, Notifier


class Fake:
    def __init__(self, kind="desktop", fail=False):
        self.name, self.kind, self.fail, self.sent = f"fake-{kind}", kind, fail, []

    def send(self, notification):
        if self.fail:
            raise OSError("no notification service")
        self.sent.append(notification)


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def test_event_names_are_the_planned_ones_plus_a_failed_backup_and_the_recheck_reminder():
    assert {event.value for event in Event} == {
        "backup_failed",
        "recording_completed",
        "recording_interrupted",
        "verification_completed",
        "verification_failed",
        "conversion_completed",
        "backup_completed",
        "low_disk_space",
        "signal_loss",
        "recheck_due",
    }


@pytest.mark.parametrize("event", list(Event))
def test_every_event_is_worded_and_delivered(event):
    backend = Fake()
    notifier = Notifier(backends=[backend])
    sent = notifier.notify(event, tape="Tape-001", detail="Extra detail.")
    assert backend.sent == [sent] and sent.delivered_by == ["fake-desktop"]
    assert sent.title and "Tape-001" in sent.body and sent.body.endswith("Extra detail.")
    critical = event in {
        Event.RECORDING_INTERRUPTED,
        Event.VERIFICATION_FAILED,
        Event.BACKUP_FAILED,
        Event.LOW_DISK_SPACE,
        Event.SIGNAL_LOSS,
    }
    assert sent.urgency == ("critical" if critical else "normal")
    assert list(notifier.history) == [sent]
    plain = notifier.notify(event.value)
    assert plain.title == sent.title and "None" not in plain.body and "{" not in plain.body


def test_disabled_events_are_not_sent():
    backend = Fake()
    settings = NotificationSettings()
    settings.set_enabled(Event.CONVERSION_COMPLETED, False)
    notifier = Notifier(settings, [backend])
    assert notifier.notify(Event.CONVERSION_COMPLETED).suppressed == "disabled"
    assert backend.sent == [] and not notifier.history
    assert notifier.notify(Event.BACKUP_COMPLETED).suppressed is None


def test_sound_is_off_by_default_and_desktop_can_be_turned_off():
    desktop, sound = Fake(), Fake("sound")
    notifier = Notifier(backends=[desktop, sound])
    notifier.notify(Event.RECORDING_COMPLETED)
    assert len(desktop.sent) == 1 and sound.sent == []
    notifier.settings.sound, notifier.settings.desktop = True, False
    notifier.notify(Event.RECORDING_COMPLETED)
    assert len(desktop.sent) == 1 and len(sound.sent) == 1
    assert len(notifier.history) == 2


def test_repeated_warnings_are_rate_limited_per_event_and_tape():
    backend, clock = Fake(), Clock()
    notifier = Notifier(NotificationSettings(repeat_interval_seconds=60), [backend], clock=clock)
    assert notifier.notify(Event.SIGNAL_LOSS, "A").suppressed is None
    clock.now += 59
    assert notifier.notify(Event.SIGNAL_LOSS, "A").suppressed == "rate_limited"
    assert notifier.notify(Event.SIGNAL_LOSS, "B").suppressed is None
    assert notifier.notify(Event.LOW_DISK_SPACE, "A").suppressed is None
    clock.now += 2
    assert notifier.notify(Event.SIGNAL_LOSS, "A").suppressed is None
    notifier.reset_rate_limit(Event.SIGNAL_LOSS, "A")
    assert notifier.notify(Event.SIGNAL_LOSS, "A").suppressed is None
    assert len(backend.sent) == 5 == len(notifier.history)
    # Ordinary events are never limited.
    assert notifier.notify(Event.RECORDING_COMPLETED, "A").suppressed is None
    assert notifier.notify(Event.RECORDING_COMPLETED, "A").suppressed is None


def test_backend_failure_never_raises_and_others_still_run():
    good = Fake()
    notifier = Notifier(backends=[Fake(fail=True), good])
    sent = notifier.notify(Event.RECORDING_INTERRUPTED, "Tape-001")
    assert sent.delivered_by == ["fake-desktop"] and len(good.sent) == 1
    assert "no notification service" in notifier.last_errors[0]
    assert notifier.notify("not_an_event").suppressed == "disabled"

    def broken_clock():
        raise RuntimeError("clock broke")

    assert Notifier(backends=[good], clock=broken_clock).notify(Event.SIGNAL_LOSS).title


def test_history_is_bounded():
    notifier = Notifier(backends=[], history_size=3)
    for number in range(5):
        notifier.notify(Event.RECORDING_COMPLETED, f"T{number}")
    assert [n.tape for n in notifier.history] == ["T2", "T3", "T4"]


def test_settings_round_trip_and_tolerate_rubbish():
    settings = NotificationSettings(sound=True, repeat_interval_seconds=30)
    settings.set_enabled(Event.SIGNAL_LOSS, False)
    again = NotificationSettings.from_dict(settings.to_dict())
    assert again == settings
    odd = NotificationSettings.from_dict(
        {
            "desktop": "yes",
            "sound": True,
            "events": {"signal_loss": False, "made_up": True, "low_disk_space": 3},
            "x": 1,
        }
    )
    assert odd.desktop is True and odd.sound is True
    assert not odd.enabled(Event.SIGNAL_LOSS) and odd.enabled(Event.LOW_DISK_SPACE)
    assert "made_up" not in odd.to_dict()["events"]
    assert NotificationSettings.from_dict(None) == NotificationSettings()


def test_commands_are_argument_lists_and_spawn_detached(monkeypatch):
    calls = []

    def popen(arguments, **options):
        calls.append((arguments, options))

    monkeypatch.setattr(N.subprocess, "Popen", popen)
    nasty = N.build(Event.RECORDING_COMPLETED, tape="--it's; $(rm -rf ~) `x`")
    N.NotifySendBackend().send(nasty)
    arguments, options = calls[0]
    assert arguments[:4] == ["notify-send", "--app-name=Capture", "--urgency=normal", "--icon=capture"]
    assert arguments[4] == "--" and arguments[5:] == [nasty.title, nasty.body]
    assert options["stdin"] == options["stdout"] == options["stderr"] == N.subprocess.DEVNULL
    assert options["start_new_session"] is True and "shell" not in options

    command = N.GdbusBackend().command(N.build(Event.SIGNAL_LOSS, tape="Mum's tape"))
    assert command[0] == "gdbus" and "org.freedesktop.Notifications.Notify" in command
    assert "Mum\\'s tape" in command[-4] and command[-2] == "{'urgency': <byte 2>}"


def test_sound_backend_picks_what_exists(monkeypatch, tmp_path):
    present = {"canberra-gtk-play"}
    monkeypatch.setattr(N.shutil, "which", lambda name: f"/usr/bin/{name}" if name in present else None)
    sound = N.SoundBackend(tmp_path)
    assert sound.command(N.build(Event.RECORDING_COMPLETED))[:3] == ["canberra-gtk-play", "-i", "complete"]
    assert sound.command(N.build(Event.SIGNAL_LOSS))[2] == "dialog-warning"
    present.clear()
    present.add("paplay")
    assert not sound.available() and sound.command(N.build(Event.SIGNAL_LOSS)) is None
    with pytest.raises(RuntimeError):
        sound.send(N.build(Event.SIGNAL_LOSS))
    (tmp_path / "complete.oga").write_bytes(b"")
    assert sound.available()
    assert sound.command(N.build(Event.BACKUP_COMPLETED)) == ["paplay", str(tmp_path / "complete.oga")]


def test_default_backends_follow_what_is_installed(monkeypatch):
    present = set()
    monkeypatch.setattr(N.shutil, "which", lambda name: f"/usr/bin/{name}" if name in present else None)
    assert N.default_backends() == []
    notifier = Notifier()
    assert notifier.notify(Event.RECORDING_COMPLETED).delivered_by == [] and len(notifier.history) == 1
    present.update({"gdbus"})
    assert [b.name for b in N.default_backends()] == ["gdbus"]
    present.update({"notify-send", "canberra-gtk-play"})
    assert [b.name for b in N.default_backends()] == ["notify-send", "sound"]
    seen = []
    notifier.add_backend(N.CallbackBackend(seen.append, name="tray"))
    assert notifier.notify(Event.BACKUP_COMPLETED).delivered_by == ["tray"] and len(seen) == 1
