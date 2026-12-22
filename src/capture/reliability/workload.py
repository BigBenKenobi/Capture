"""Decide how much background work may run, so recording always comes first.

Priorities, highest first (plan section 2.8):

1. Video and audio acquisition
2. Master recording and audit evidence
3. Capture health monitoring
4. Live preview
5. Integrity verification
6. Conversion and restoration
7. Thumbnail generation and library indexing

Items 1 to 4 belong to the recorder. This module governs 5 to 7: background
jobs run at idle CPU and disk priority, at most one runs while a tape is
recording, and all of them are paused the moment the recording shows strain.
"""

import os
from dataclasses import dataclass

# Background job kinds, most important first.
KINDS = ("verification", "conversion", "restoration", "thumbnail", "index")


def priority(kind):
    return KINDS.index(kind) if kind in KINDS else len(KINDS)


@dataclass(frozen=True)
class WorkloadPolicy:
    max_jobs_idle: int = 2  # when nothing is recording
    max_jobs_recording: int = 1
    load_per_cpu_limit: float = 0.85  # 1-minute load average divided by CPU count
    write_lag_limit: float = 1.5  # seconds since the master last grew
    resume_after: float = 30.0  # calm seconds required before paused work resumes


DEFAULT_POLICY = WorkloadPolicy()


@dataclass(frozen=True)
class Decision:
    max_running: int
    pause: bool
    reasons: tuple = ()


def assess_risk(health=None, load=None, cpus=None, policy=DEFAULT_POLICY):
    """List the reasons a running recording is under strain (empty list: it is fine).

    ``health`` is a :class:`~capture.reliability.health.HealthSnapshot` or its dict.
    """
    reasons = []
    values = health if isinstance(health, dict) else (health.as_dict() if health is not None else {})
    lag = values.get("seconds_since_last_write")
    if lag is not None and lag > policy.write_lag_limit:
        reasons.append(f"the master has not grown for {lag:.1f}s")
    if values.get("disk_level") in ("critical", "stop"):
        reasons.append("disk space is critically low")
    if any(
        event.get("certainty") == "proven" and event.get("kind") != "audio_clipping"
        for event in values.get("active_signal_events", [])
    ):
        reasons.append("the capture is reporting a fault")
    if load is None:
        try:
            load = os.getloadavg()[0]
        except OSError:
            load = None
    cpus = cpus or os.cpu_count() or 1
    if load is not None and load / cpus > policy.load_per_cpu_limit:
        reasons.append(f"the computer is busy (load {load:.1f} on {cpus} CPUs)")
    return reasons


class WorkloadGovernor:
    """Call :meth:`decide` regularly; apply the answer with the job runner."""

    def __init__(self, policy=DEFAULT_POLICY):
        self.policy = policy
        self._calm_since = None
        self._paused = False
        self._missing_frames = 0

    def decide(self, now, recording, health=None, load=None, cpus=None):
        policy = self.policy
        if not recording:
            self._paused, self._calm_since, self._missing_frames = False, None, 0
            return Decision(policy.max_jobs_idle, False)
        reasons = assess_risk(health, load, cpus, policy)
        values = health if isinstance(health, dict) else (health.as_dict() if health is not None else {})
        missing = values.get("missing_frames") or 0
        if missing > self._missing_frames:
            reasons.append("video frames went missing")
        self._missing_frames = max(missing, self._missing_frames)
        if reasons:
            self._paused, self._calm_since = True, None
            return Decision(0, True, tuple(reasons))
        if self._paused:
            self._calm_since = now if self._calm_since is None else self._calm_since
            if now - self._calm_since < policy.resume_after:
                return Decision(0, True, ("waiting for the recording to stay steady",))
            self._paused = False
        return Decision(policy.max_jobs_recording, False)


class PauseSwitch:
    """Apply the governor's pause decisions to work that someone else may also pause.

    ``target`` needs ``running()``, ``pause()`` and ``resume()``. Work is only
    resumed here if it was paused here: a queue the operator paused by hand, or
    never started, is left alone.
    """

    def __init__(self, target):
        self.target = target
        self.paused_here = False
        self.reasons = ()

    def apply(self, decision):
        """Follow ``decision`` (a :class:`Decision`). Returns ``"paused"``, ``"resumed"`` or ``None``."""
        if decision.pause:
            self.reasons = tuple(decision.reasons)
            if self.target.running():
                self.target.pause()
                self.paused_here = True
                return "paused"
            return None
        if self.paused_here:
            self.paused_here = False
            self.reasons = ()
            if not self.target.running():
                self.target.resume()
                return "resumed"
        return None
