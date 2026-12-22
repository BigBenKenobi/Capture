"""Turn what the recording guard reports into notifications.

The guard publishes a health snapshot about twice a second.  ``RecordingWatch``
looks only at changes between snapshots, so a condition is announced when it
begins (and again when it gets worse), never on every snapshot.  Like the
notifier itself, nothing here raises or waits: a notification must never
disturb a recording.
"""

from __future__ import annotations

from typing import Any

from capture.notifications.notifier import Event, Notifier

# Conditions that mean the picture has probably gone, as opposed to a dark or quiet part of the tape.
SIGNAL_LOSS_KINDS = frozenset({"signal_loss", "missing_frames", "blue_screen"})
DISK_LEVELS = {"warning": 1, "critical": 2, "stop": 3}
DISK_DETAIL = {
    "critical": "The disk is nearly full. Free some space now or the recording will be stopped.",
    "stop": "The disk is almost full. The recording is being stopped and finished properly.",
}
DISCONNECTED = "The capture device is no longer connected. Check the USB cable."


def _field(snapshot: Any, name: str, default: Any = None) -> Any:
    if isinstance(snapshot, dict):
        return snapshot.get(name, default)
    return getattr(snapshot, name, default)


class RecordingWatch:
    """Feed it every health snapshot of a recording, then ``finished`` once at the end."""

    def __init__(self, notifier: Notifier):
        self.notifier = notifier
        self.reset()

    def reset(self, tape: str | None = None) -> None:
        """Start watching a new recording."""
        self.tape = tape
        self._disk = 0
        self._signal: set[str] = set()
        self._disconnected = False

    def health(self, snapshot: Any) -> None:
        try:
            self._check_disk(snapshot)
            self._check_signal(snapshot)
        except Exception as error:  # noqa: BLE001 - never let a notification problem reach the recorder
            self.notifier.last_errors.append(f"recording watch: {error or type(error).__name__}")

    def _check_disk(self, snapshot: Any) -> None:
        name = _field(snapshot, "disk_level")
        level = DISK_LEVELS.get(name, 0)
        if level > self._disk:
            # Getting worse is news even if a warning went out a minute ago.
            self.notifier.reset_rate_limit(Event.LOW_DISK_SPACE, self.tape)
            self.notifier.notify(Event.LOW_DISK_SPACE, tape=self.tape, detail=DISK_DETAIL.get(name))
        self._disk = level

    def _check_signal(self, snapshot: Any) -> None:
        active: dict[str, str] = {}
        for event in _field(snapshot, "active_signal_events", []) or []:
            if isinstance(event, dict) and event.get("kind") in SIGNAL_LOSS_KINDS:
                active[event["kind"]] = str(event.get("message") or "")
        started = [kind for kind in active if kind not in self._signal]
        if started:
            self.notifier.notify(Event.SIGNAL_LOSS, tape=self.tape, detail=active[started[0]] or None)
        elif self._signal and not active:
            # The picture came back, so the next loss is announced at once.
            self.notifier.reset_rate_limit(Event.SIGNAL_LOSS, self.tape)
        self._signal = set(active)

        disconnected = _field(snapshot, "device_connected") is False
        if disconnected and not self._disconnected:
            self.notifier.reset_rate_limit(Event.SIGNAL_LOSS, self.tape)
            self.notifier.notify(Event.SIGNAL_LOSS, tape=self.tape, detail=DISCONNECTED)
        self._disconnected = disconnected

    def finished(self, interrupted: bool, verified: bool | None, tape: str | None = None, detail: str | None = None):
        """The recording ended.  ``verified`` is None when the checks have not run yet."""
        tape = tape or self.tape
        sent = [
            self.notifier.notify(
                Event.RECORDING_INTERRUPTED if interrupted else Event.RECORDING_COMPLETED,
                tape=tape,
                detail=detail if interrupted else None,
            )
        ]
        if verified is not None:
            sent.append(
                self.notifier.notify(Event.VERIFICATION_COMPLETED if verified else Event.VERIFICATION_FAILED, tape=tape)
            )
        self.reset()
        return sent
