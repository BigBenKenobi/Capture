"""End-of-tape monitoring.

Three modes:

1. ``monitor`` (default): watch and report; never stop the recording.
2. ``auto_stop``: when the picture has been blank, blue or lost for long enough, start a
   visible countdown and stop when it runs out unless the person cancels or the picture
   returns.
3. ``fixed_duration``: stop at a set recording length, whatever the picture shows.

A blank stretch does not mean the tape has ended: tapes have gaps between recordings.
So the wording is always "possible end of tape", detection needs a sustained condition,
a returning picture cancels everything, and the default mode only reports.

The monitor decides *when to ask for a stop*; it never touches the master. Blank sections
stay in the master exactly as captured. The recorder performs the stop through its normal
graceful shutdown.

The monitor is a plain state machine driven by ``update(elapsed, condition)``, so it can be
fed by the live detectors, by tests, or by replaying a finished recording.
This module needs only the standard library.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..events import QualityEvent

MODES = ("monitor", "auto_stop", "fixed_duration")

# Picture conditions the monitor understands. Anything else counts as a normal picture.
NORMAL = "normal"
BLANK = "blank"
BLUE = "blue"
SNOW = "snow"  # Static: what many players show after the last recording when they do not switch to blue.
NO_SIGNAL = "no_signal"
ENDING = (BLANK, BLUE, SNOW, NO_SIGNAL)

# Kinds of live signal event that describe each condition.
EVENT_CONDITIONS = {"blank_video": BLANK, "blue_screen": BLUE, "signal_loss": NO_SIGNAL, "missing_frames": NO_SIGNAL}

DESCRIPTIONS = {
    BLANK: "a blank picture",
    BLUE: "a blue screen",
    SNOW: "static (snow)",
    NO_SIGNAL: "no video signal",
}


@dataclass
class EndOfTapeSettings:
    mode: str = "monitor"
    detect_after_seconds: float = 120.0  # Sustained blank/blue/lost picture before it counts.
    stop_delay_seconds: float = 60.0  # Countdown length in auto_stop mode.
    fixed_duration_seconds: float | None = None
    tolerate_gap_seconds: float = 2.0  # Brief flickers of picture do not restart the wait.

    def problems(self) -> list[str]:
        issues = []
        if self.mode not in MODES:
            issues.append("Choose monitor only, automatic stop or fixed duration.")
        if self.detect_after_seconds < 5:
            issues.append("Wait at least 5 seconds of blank picture before suspecting the end of the tape.")
        if self.stop_delay_seconds < 5:
            issues.append("Allow at least 5 seconds to cancel an automatic stop.")
        if self.mode == "fixed_duration" and not (self.fixed_duration_seconds and self.fixed_duration_seconds > 0):
            issues.append("Set the recording length for a fixed-duration recording.")
        if self.tolerate_gap_seconds < 0:
            issues.append("The flicker allowance cannot be negative.")
        return issues

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "detect_after_seconds": self.detect_after_seconds,
            "stop_delay_seconds": self.stop_delay_seconds,
            "fixed_duration_seconds": self.fixed_duration_seconds,
            "tolerate_gap_seconds": self.tolerate_gap_seconds,
        }


@dataclass
class Status:
    """What the recorder and the screen need to know after each update."""

    state: str  # "watching", "waiting", "suspected", "countdown", "stopping".
    stop_requested: bool = False  # True exactly once, when the recorder should stop.
    condition: str = NORMAL
    condition_seconds: float = 0.0  # How long the condition has lasted.
    countdown_seconds: float | None = None  # Seconds until the automatic stop.
    message: str = ""


@dataclass
class EndOfTapeMonitor:
    settings: EndOfTapeSettings = field(default_factory=EndOfTapeSettings)
    decisions: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        issues = self.settings.problems()
        if issues:
            raise ValueError(" ".join(issues))
        self._since: float | None = None  # When the current ending condition began.
        self._condition = NORMAL
        self._last_ending: float | None = None  # Last time an ending condition was seen.
        self._suspected_at: float | None = None
        self._cancelled = False  # The person cancelled the stop for this stretch.
        self._stopped = False
        self._last_elapsed = 0.0
        self._log(
            0.0,
            "started",
            f"End-of-tape monitoring started in {self.settings.mode.replace('_', ' ')} mode.",
            settings=self.settings.to_dict(),
        )

    def _log(self, elapsed: float, decision: str, message: str, **detail: Any) -> None:
        self.decisions.append(
            {"elapsed_seconds": round(elapsed, 3), "decision": decision, "message": message, **detail}
        )

    @property
    def stopped(self) -> bool:
        return self._stopped

    def update(self, elapsed: float, condition: str = NORMAL) -> Status:
        """Report the picture condition at ``elapsed`` seconds of recording."""
        self._last_elapsed = elapsed
        settings = self.settings
        if self._stopped:
            return Status("stopping", False, condition, message="Stop already requested.")

        if settings.mode == "fixed_duration":
            remaining = settings.fixed_duration_seconds - elapsed
            if remaining <= 0:
                self._stopped = True
                self._log(
                    elapsed,
                    "stop",
                    f"Fixed recording length of {_clock(settings.fixed_duration_seconds)} reached; stopping.",
                    reason="fixed_duration",
                )
                return Status(
                    "stopping",
                    True,
                    condition,
                    countdown_seconds=0.0,
                    message="The set recording length has been reached.",
                )

        ending = condition in ENDING
        if ending:
            if self._since is None:
                self._since = elapsed
                self._condition = condition
            elif condition != self._condition:
                self._condition = condition  # Black turning to blue is still the same quiet stretch.
            self._last_ending = elapsed
        elif self._since is not None and elapsed - self._last_ending > settings.tolerate_gap_seconds:
            lasted = self._last_ending - self._since
            if self._suspected_at is not None:
                self._log(
                    elapsed,
                    "resumed",
                    f"The picture returned after {_clock(lasted)} of "
                    f"{DESCRIPTIONS[self._condition]}. It was a gap, not the end of the tape; recording continues.",
                    condition=self._condition,
                    condition_seconds=round(lasted, 3),
                )
            self._since = self._last_ending = self._suspected_at = None
            self._condition = NORMAL
            self._cancelled = False

        if self._since is None:
            return self._idle(elapsed, condition)

        lasted = elapsed - self._since
        described = DESCRIPTIONS[self._condition]
        if lasted < settings.detect_after_seconds:
            return Status(
                "waiting", False, self._condition, lasted, message=f"Seeing {described} for {_clock(lasted)}."
            )
        if self._suspected_at is None:
            self._suspected_at = elapsed
            action = (
                "An automatic stop will follow unless cancelled."
                if settings.mode == "auto_stop"
                else "Recording continues; stop it yourself when the tape has finished."
            )
            self._log(
                elapsed,
                "suspected",
                f"Possible end of tape: {described} for {_clock(lasted)}. {action}",
                condition=self._condition,
                condition_started_seconds=round(self._since, 3),
            )
        if settings.mode != "auto_stop" or self._cancelled:
            return Status(
                "suspected",
                False,
                self._condition,
                lasted,
                message=f"Possible end of tape: {described} for {_clock(lasted)}. Recording continues.",
            )
        remaining = settings.stop_delay_seconds - (elapsed - self._suspected_at)
        if remaining > 0:
            return Status(
                "countdown",
                False,
                self._condition,
                lasted,
                remaining,
                f"Possible end of tape. Stopping in {_clock(remaining)} unless cancelled.",
            )
        self._stopped = True
        self._log(
            elapsed,
            "stop",
            f"Stopping automatically after {_clock(lasted)} of {described} "
            "and an uncancelled countdown. The blank section stays in the master.",
            reason="auto_stop",
            condition=self._condition,
            condition_started_seconds=round(self._since, 3),
        )
        return Status("stopping", True, self._condition, lasted, 0.0, "Stopping: possible end of tape.")

    def _idle(self, elapsed: float, condition: str) -> Status:
        if self.settings.mode == "fixed_duration":
            remaining = self.settings.fixed_duration_seconds - elapsed
            return Status(
                "watching",
                False,
                condition,
                countdown_seconds=remaining,
                message=f"Recording stops in {_clock(remaining)}.",
            )
        return Status("watching", False, condition)

    def cancel(self) -> bool:
        """Cancel the pending automatic stop. Recording continues through this blank stretch;
        a later, separate blank stretch can start a new countdown."""
        if self._stopped or self._suspected_at is None or self._cancelled or self.settings.mode != "auto_stop":
            return False
        self._cancelled = True
        self._log(self._last_elapsed, "cancelled", "Automatic stop cancelled by the operator; recording continues.")
        return True

    def feed_event(self, event: QualityEvent, elapsed: float) -> Status:
        """Drive the monitor from a live signal event that is open at ``elapsed`` seconds."""
        condition = EVENT_CONDITIONS.get(event.kind, NORMAL)
        active = event.start <= elapsed and (event.end is None or event.end >= elapsed)
        return self.update(elapsed, condition if active else NORMAL)

    def events(self) -> list[QualityEvent]:
        """The decisions as timeline events, so they can be reviewed with the recording."""
        result = []
        for decision in self.decisions:
            if decision["decision"] == "started":
                continue
            result.append(
                QualityEvent(
                    kind="end_of_tape",
                    start=decision["elapsed_seconds"],
                    end=decision["elapsed_seconds"],
                    severity="warning" if decision["decision"] in ("suspected", "stop") else "info",
                    source="end_of_tape_monitor",
                    confidence=None,
                    message=decision["message"],
                    detail={
                        "certainty": "suspected" if decision["decision"] == "suspected" else "proven",
                        **{key: value for key, value in decision.items() if key not in ("elapsed_seconds", "message")},
                    },
                )
            )
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "capture.end-of-tape-log",
            "schema_version": 1,
            "settings": self.settings.to_dict(),
            "stopped": self._stopped,
            "decisions": self.decisions,
        }


def _clock(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    if minutes:
        return f"{minutes} min {seconds:02d} s"
    return f"{seconds} s"


# Static has no picture in it: each point is unrelated to its neighbour, so the average step
# between neighbours is about 1.13 times the overall spread. Generated static, limited to a
# tape's bandwidth and passed through the live view's scaler, measured 0.5 to 1.0; test
# pictures measured 0.02 to 0.08, and 0.18 under very heavy added noise. Not yet measured on
# a real player's static.
SNOW_ROUGHNESS = 0.4
SNOW_SPREAD = 10.0


def classify_picture(
    mean_y: float,
    mean_u: float,
    mean_v: float,
    spread_y: float,
    spread_chroma: float = 0.0,
    roughness: float = 0.0,
) -> str:
    """Rough picture condition from frame statistics (0-255 scale, chroma centred on 128).

    ``blank``: flat and near black. ``blue``: flat and strongly blue, as VCRs show without
    a signal. ``snow``: strong brightness noise with no picture structure and no colour cast;
    ``roughness`` is the mean brightness step between neighbouring points divided by
    ``spread_y`` (the smaller of across and down), 0 when not measured. A dark scene with any
    detail is ``normal``. This is a hint for monitoring; on its own it proves nothing about
    the tape.
    """
    if roughness >= SNOW_ROUGHNESS and spread_y >= SNOW_SPREAD and abs(mean_u - 128) < 10 and abs(mean_v - 128) < 10:
        return SNOW
    flat = spread_y < 6.0 and spread_chroma < 6.0
    if not flat:
        return NORMAL
    if mean_u - 128 > 35 and mean_v < 138 and mean_u - mean_v > 40:
        return BLUE
    if mean_y < 40 and abs(mean_u - 128) < 12 and abs(mean_v - 128) < 12:
        return BLANK
    return NORMAL
