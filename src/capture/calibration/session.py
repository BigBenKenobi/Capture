"""Calibration for one recording session: the glue between measurements, evidence and state.

These are the calls the application screens and the converter use:

- ``analyse_field_order`` / ``field_order_for``: measure, then decide which field order to use.
- ``record_sync`` / ``correction_for``: store a sync measurement, set the session's physical
  sync state, and describe the correction for derived copies.
- ``record_signal_quality``: set the session's signal quality state from its timeline.

A session's physical sync state only ever changes because a measurement was recorded here.
Nothing in this module writes to a master.
"""

from __future__ import annotations

import logging
import os
from dataclasses import fields
from pathlib import Path
from typing import Any

from ..events import Timeline
from . import profiles
from .field_order import FieldOrderAnalysis, FieldOrderDecision, decide

log = logging.getLogger("capture.calibration")


def _is_session(session: Path) -> bool:
    return (session / "session.json").exists()


def _analysis_from(document: dict[str, Any] | None) -> FieldOrderAnalysis | None:
    if not document:
        return None
    names = {item.name for item in fields(FieldOrderAnalysis)}
    try:
        analysis = FieldOrderAnalysis(**{key: value for key, value in document.items() if key in names})
    except TypeError:
        return None
    if analysis.order not in ("tff", "bff"):
        analysis.order, analysis.confidence, analysis.confidence_label = "unknown", 0.0, "none"
    return analysis


def field_order_for(session: str | os.PathLike, device: profiles.DeviceProfile | None = None) -> FieldOrderDecision:
    """The field order to use for this session, from its own evidence and overrides.

    Reads stored evidence only (no decoding). The device profile is a stand-in of last
    resort and is flagged for review; another tape's result is never consulted.
    """
    session = Path(session)
    analysis = _analysis_from(profiles.latest_evidence(session, "field-order"))
    overrides = profiles.load_overrides(session)
    return decide(
        analysis,
        tape_override=overrides.field_order,
        device_order=device.field_order.order if device else None,
        device_confidence=device.field_order.confidence if device else None,
    )


def analyse_field_order(
    session: str | os.PathLike,
    master: str = "master.mkv",
    device: profiles.DeviceProfile | None = None,
    progress=None,
    **options: Any,
) -> FieldOrderDecision:
    """Measure field order from the session's master, save the evidence and return the decision."""
    from .field_order import analyse_file  # Needs NumPy; imported late so decisions work without it.

    session = Path(session)
    analysis = analyse_file(session / master, progress=progress, **options)
    profiles.save_evidence(session, "field-order", {**analysis.to_dict(), "recording": master})
    decision = field_order_for(session, device)
    log.info("Field order for %s: %s from %s (%s)", session.name, decision.order, decision.source, analysis.reason)
    return decision


def set_field_order(session: str | os.PathLike, order: str | None, note: str = "") -> FieldOrderDecision:
    """Set (``tff``/``bff``) or clear (``None``) the manual field order for this tape."""
    overrides = profiles.load_overrides(session)
    overrides.field_order = order
    if note:
        overrides.note = note
    profiles.save_overrides(session, overrides)
    log.info("Field order override for %s set to %s", Path(session).name, order or "automatic")
    return field_order_for(session)


def record_sync(session: str | os.PathLike, measurement, recording: str = "master.mkv") -> Path:
    """Save a sync measurement as evidence and update the session's physical sync state.

    ``verified`` and ``correction_required`` set the state. An ``unverified`` measurement is
    kept as evidence but changes nothing: weak evidence must not erase an earlier verdict,
    and must not create one.
    """
    from capture.metadata.session import update_state
    from capture.metadata.states import PhysicalSyncState

    session = Path(session)
    path = profiles.save_evidence(session, "audio-sync", {**measurement.to_dict(), "recording": recording})
    states = {
        "verified": PhysicalSyncState.VERIFIED,
        "correction_required": PhysicalSyncState.CORRECTION_REQUIRED,
    }
    if measurement.verdict in states and _is_session(session):
        update_state(
            session,
            reason=f"Audio sync measurement ({path.name}): {measurement.explanation}",
            physical_sync=states[measurement.verdict],
        )
    log.info("Audio sync for %s: %s (%s)", session.name, measurement.verdict, measurement.explanation)
    return path


def correction_for(session: str | os.PathLike):
    """The audio timing correction for derived copies of this session.

    The person's override wins. Otherwise the latest measurement is used, but only when it
    called for a correction and supports one (constant offset or steady drift). Anything
    else gives no correction: copies are never shifted on a guess.
    """
    from .audio_sync import SyncCorrection  # Needs NumPy.

    overrides = profiles.load_overrides(session)
    if overrides.audio_offset_ms is not None or overrides.audio_rate_ppm is not None:
        return SyncCorrection(overrides.audio_offset_ms or 0.0, overrides.audio_rate_ppm or 0.0)
    evidence = profiles.latest_evidence(session, "audio-sync") or {}
    offset = evidence.get("offset_ms")
    if (
        evidence.get("verdict") != "correction_required"
        or evidence.get("condition") not in ("constant", "drift")
        or not isinstance(offset, (int, float))
    ):
        return SyncCorrection()
    drift = evidence.get("drift_ppm") if evidence.get("condition") == "drift" else 0.0
    return SyncCorrection(float(offset), float(drift or 0.0))


def record_signal_quality(session: str | os.PathLike) -> str:
    """Set the session's signal quality state from its timeline and return it."""
    from capture.metadata.session import update_state
    from capture.metadata.states import SignalQualityState

    session = Path(session)
    quality = Timeline(session).summary()["signal_quality"]
    if _is_session(session):
        update_state(session, reason="Quality events reviewed", signal_quality=SignalQualityState(quality))
    return quality
