"""Desktop notifications and optional sounds for long unattended captures.

Recording always has priority, so nothing here may slow it down or stop it:
``Notifier.notify`` never raises and never waits.  Helper programs are started
detached with no pipes and are not waited for.  When no notification program
is installed, notifications are simply kept in ``Notifier.history`` for the
window to show.
"""

from __future__ import annotations

import enum
import shutil
import subprocess
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

APP_NAME = "Capture"
DEFAULT_ICON = "capture"
SOUND_FOLDER = Path("/usr/share/sounds/freedesktop/stereo")


class Event(enum.Enum):
    RECORDING_COMPLETED = "recording_completed"
    RECORDING_INTERRUPTED = "recording_interrupted"
    VERIFICATION_COMPLETED = "verification_completed"
    VERIFICATION_FAILED = "verification_failed"
    CONVERSION_COMPLETED = "conversion_completed"
    BACKUP_COMPLETED = "backup_completed"
    BACKUP_FAILED = "backup_failed"
    LOW_DISK_SPACE = "low_disk_space"
    SIGNAL_LOSS = "signal_loss"
    RECHECK_DUE = "recheck_due"


CRITICAL = frozenset(
    {
        Event.RECORDING_INTERRUPTED,
        Event.VERIFICATION_FAILED,
        Event.BACKUP_FAILED,
        Event.LOW_DISK_SPACE,
        Event.SIGNAL_LOSS,
    }
)
RATE_LIMITED = frozenset({Event.LOW_DISK_SPACE, Event.SIGNAL_LOSS})

# (title, body with a tape name, body without one)
_WORDING: dict[Event, tuple[str, str, str]] = {
    Event.RECORDING_COMPLETED: (
        "Recording finished",
        "{tape} has been recorded and saved.",
        "The recording has been saved.",
    ),
    Event.RECORDING_INTERRUPTED: (
        "Recording interrupted",
        "The recording of {tape} stopped unexpectedly. What was captured so far has been kept.",
        "The recording stopped unexpectedly. What was captured so far has been kept.",
    ),
    Event.VERIFICATION_COMPLETED: (
        "Verification passed",
        "{tape} was checked and no problems were found.",
        "The recording was checked and no problems were found.",
    ),
    Event.VERIFICATION_FAILED: (
        "Verification failed",
        "The checks on {tape} found a problem. Keep the tape and review the report.",
        "The checks found a problem. Keep the tape and review the report.",
    ),
    Event.CONVERSION_COMPLETED: (
        "Conversion finished",
        "The viewing copy of {tape} is ready.",
        "The viewing copy is ready.",
    ),
    Event.BACKUP_COMPLETED: (
        "Backup finished",
        "{tape} has been copied to the backup and the copy was checked.",
        "The backup copy has been made and checked.",
    ),
    Event.BACKUP_FAILED: (
        "Backup not finished",
        "{tape} could not be backed up. The recording itself is unchanged.",
        "A backup could not be finished. The recordings themselves are unchanged.",
    ),
    Event.LOW_DISK_SPACE: (
        "Disk space is running low",
        "There may not be enough room to finish recording {tape}.",
        "There may not be enough room to finish the recording.",
    ),
    Event.SIGNAL_LOSS: (
        "Video signal lost",
        "No picture is arriving for {tape}. Recording continues; check the player and the cables.",
        "No picture is arriving. Recording continues; check the player and the cables.",
    ),
    Event.RECHECK_DUE: (
        "Time to check stored recordings",
        "{tape} has not been checked for a while. Open the Library to check it again.",
        "Some recordings have not been checked for a while. Open the Library to check them again.",
    ),
}


@dataclass
class NotificationSettings:
    """What the person wants to be told about, and how."""

    desktop: bool = True
    sound: bool = False
    events: dict[str, bool] = field(default_factory=lambda: {event.value: True for event in Event})
    repeat_interval_seconds: float = 300.0

    def enabled(self, event: Event) -> bool:
        return bool(self.events.get(event.value, True))

    def set_enabled(self, event: Event, enabled: bool) -> None:
        self.events[event.value] = bool(enabled)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "desktop": self.desktop,
            "sound": self.sound,
            "repeat_interval_seconds": self.repeat_interval_seconds,
            "events": {event.value: self.enabled(event) for event in Event},
        }

    @classmethod
    def from_dict(cls, raw: Any) -> NotificationSettings:
        """Build settings from saved data, ignoring unknown keys and wrong types."""
        settings = cls()
        if not isinstance(raw, dict):
            return settings
        if isinstance(raw.get("desktop"), bool):
            settings.desktop = raw["desktop"]
        if isinstance(raw.get("sound"), bool):
            settings.sound = raw["sound"]
        interval = raw.get("repeat_interval_seconds")
        if isinstance(interval, (int, float)) and not isinstance(interval, bool) and interval >= 0:
            settings.repeat_interval_seconds = float(interval)
        events = raw.get("events")
        if isinstance(events, dict):
            for event in Event:
                if isinstance(events.get(event.value), bool):
                    settings.events[event.value] = events[event.value]
        return settings


@dataclass
class Notification:
    """One notification, as built and as (not) delivered."""

    event: Event
    title: str
    body: str
    urgency: str  # "normal" or "critical"
    tape: str | None = None
    detail: str | None = None
    time: float = 0.0
    suppressed: str | None = None  # None, "disabled" or "rate_limited"
    delivered_by: list[str] = field(default_factory=list)

    @property
    def critical(self) -> bool:
        return self.urgency == "critical"


class Backend(Protocol):
    name: str
    kind: str  # "desktop" or "sound"

    def send(self, notification: Notification) -> None: ...


def _spawn(arguments: Sequence[str]) -> None:
    """Start a helper program and walk away: no shell, no pipes, no waiting."""
    subprocess.Popen(
        list(arguments),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


class NotifySendBackend:
    """Desktop notification through ``notify-send`` (libnotify)."""

    name = "notify-send"
    kind = "desktop"

    def __init__(self, program: str = "notify-send", icon: str = DEFAULT_ICON):
        self.program = program
        self.icon = icon

    @staticmethod
    def available() -> bool:
        return shutil.which("notify-send") is not None

    def command(self, notification: Notification) -> list[str]:
        return [
            self.program,
            f"--app-name={APP_NAME}",
            f"--urgency={notification.urgency}",
            f"--icon={self.icon}",
            "--",
            notification.title,
            notification.body,
        ]

    def send(self, notification: Notification) -> None:
        _spawn(self.command(notification))


def _gvariant_string(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n").replace("\r", "")
    return f"'{escaped}'"


class GdbusBackend:
    """Desktop notification by calling the notification service directly with ``gdbus``."""

    name = "gdbus"
    kind = "desktop"

    def __init__(self, program: str = "gdbus", icon: str = DEFAULT_ICON):
        self.program = program
        self.icon = icon

    @staticmethod
    def available() -> bool:
        return shutil.which("gdbus") is not None

    def command(self, notification: Notification) -> list[str]:
        urgency = 2 if notification.critical else 1
        return [
            self.program,
            "call",
            "--session",
            "--dest",
            "org.freedesktop.Notifications",
            "--object-path",
            "/org/freedesktop/Notifications",
            "--method",
            "org.freedesktop.Notifications.Notify",
            "--",
            _gvariant_string(APP_NAME),
            "uint32 0",
            _gvariant_string(self.icon),
            _gvariant_string(notification.title),
            _gvariant_string(notification.body),
            "@as []",
            f"{{'urgency': <byte {urgency}>}}",
            "int32 -1",
        ]

    def send(self, notification: Notification) -> None:
        _spawn(self.command(notification))


class SoundBackend:
    """A short sound: ``canberra-gtk-play``, or ``paplay`` of a freedesktop sound file."""

    name = "sound"
    kind = "sound"

    def __init__(self, sound_folder: Path | str = SOUND_FOLDER):
        self.sound_folder = Path(sound_folder)

    @staticmethod
    def sound_id(notification: Notification) -> str:
        return "dialog-warning" if notification.critical else "complete"

    def available(self) -> bool:
        if shutil.which("canberra-gtk-play"):
            return True
        return shutil.which("paplay") is not None and (self.sound_folder / "complete.oga").exists()

    def command(self, notification: Notification) -> list[str] | None:
        sound = self.sound_id(notification)
        if shutil.which("canberra-gtk-play"):
            return ["canberra-gtk-play", "-i", sound, "-d", APP_NAME]
        file = self.sound_folder / f"{sound}.oga"
        if shutil.which("paplay") and file.exists():
            return ["paplay", str(file)]
        return None

    def send(self, notification: Notification) -> None:
        command = self.command(notification)
        if command is None:
            raise RuntimeError("No program is available to play a notification sound.")
        _spawn(command)


class CallbackBackend:
    """Hand the notification to a function, for example a Qt tray icon."""

    def __init__(self, function: Callable[[Notification], Any], name: str = "callback", kind: str = "desktop"):
        self.function = function
        self.name = name
        self.kind = kind

    def send(self, notification: Notification) -> None:
        self.function(notification)


def default_backends() -> list[Backend]:
    """The backends that can work on this machine; an empty list when none can."""
    backends: list[Backend] = []
    if NotifySendBackend.available():
        backends.append(NotifySendBackend())
    elif GdbusBackend.available():
        backends.append(GdbusBackend())
    sound = SoundBackend()
    if sound.available():
        backends.append(sound)
    return backends


def build(event: Event, tape: str | None = None, detail: str | None = None) -> Notification:
    """The plain-language notification for an event."""
    title, with_tape, without_tape = _WORDING[event]
    body = with_tape.format(tape=tape) if tape else without_tape
    if detail:
        body = f"{body}\n{detail}"
    return Notification(event, title, body, "critical" if event in CRITICAL else "normal", tape, detail)


class Notifier:
    """Builds notifications, applies the person's preferences and delivers them."""

    def __init__(
        self,
        settings: NotificationSettings | None = None,
        backends: Sequence[Backend] | None = None,
        clock: Callable[[], float] = time.monotonic,
        history_size: int = 200,
    ):
        self.settings = settings or NotificationSettings()
        self._backends = backends
        self._clock = clock
        self.history: deque[Notification] = deque(maxlen=history_size)
        self.last_errors: deque[str] = deque(maxlen=50)
        self._last_sent: dict[tuple[Event, str | None], float] = {}

    @property
    def backends(self) -> list[Backend]:
        if self._backends is None:
            try:
                self._backends = default_backends()
            except Exception as error:  # noqa: BLE001
                self.last_errors.append(f"finding notification programs: {error}")
                self._backends = []
        return list(self._backends)

    def add_backend(self, backend: Backend) -> None:
        self._backends = [*self.backends, backend]

    def reset_rate_limit(self, event: Event | None = None, tape: str | None = None) -> None:
        """Forget earlier warnings, e.g. when the signal came back, so the next loss is announced at once."""
        if event is None:
            self._last_sent.clear()
        else:
            self._last_sent.pop((event, tape), None)

    def notify(self, event: Event | str, tape: str | None = None, detail: str | None = None) -> Notification:
        """Announce an event.  Never raises and never waits for a helper program."""
        try:
            event = event if isinstance(event, Event) else Event(event)
        except ValueError:
            self.last_errors.append(f"unknown notification event: {event!r}")
            return Notification(Event.RECORDING_COMPLETED, "", "", "normal", tape, detail, suppressed="disabled")
        notification = build(event, tape, detail)
        try:
            now = self._clock()
            notification.time = time.time()
            if not self.settings.enabled(event):
                notification.suppressed = "disabled"
                return notification
            if event in RATE_LIMITED:
                key = (event, tape)
                previous = self._last_sent.get(key)
                if previous is not None and now - previous < self.settings.repeat_interval_seconds:
                    notification.suppressed = "rate_limited"
                    return notification
                self._last_sent[key] = now
            self.history.append(notification)
            self._deliver(notification)
        except Exception as error:  # noqa: BLE001 - a notification must never disturb a recording
            self.last_errors.append(f"{event.value}: {error}")
        return notification

    def _deliver(self, notification: Notification) -> None:
        for backend in self.backends:
            kind = getattr(backend, "kind", "desktop")
            if kind == "sound" and not self.settings.sound:
                continue
            if kind != "sound" and not self.settings.desktop:
                continue
            name = getattr(backend, "name", type(backend).__name__)
            try:
                backend.send(notification)
                notification.delivered_by.append(name)
            except Exception as error:  # noqa: BLE001
                self.last_errors.append(f"{name}: {error or type(error).__name__}")
