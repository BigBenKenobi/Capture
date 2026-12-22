import json

import pytest

from capture.calibration import profiles, session
from capture.calibration.field_order import FieldOrderAnalysis
from capture.events import EventLog, QualityEvent
from capture.metadata.session import load_session
from capture.metadata.states import PhysicalSyncState, SignalQualityState


@pytest.fixture
def tape(tmp_path):
    folder = tmp_path / "Tape-001"
    folder.mkdir()
    (folder / "session.json").write_text(json.dumps({"arguments": {"duration": None}}))
    return folder


def evidence(order, label="high"):
    analysis = FieldOrderAnalysis(order=order, confidence=0.95 if order != "unknown" else 0.0, reason="Measured.")
    analysis.confidence_label = label if order != "unknown" else "none"
    return analysis.to_dict()


def test_field_order_comes_from_this_tapes_own_evidence(tape):
    assert session.field_order_for(tape).order == "unknown"
    profiles.save_evidence(tape, "field-order", evidence("bff"))
    decision = session.field_order_for(tape)
    assert (decision.order, decision.source, decision.needs_review) == ("bff", "recording_analysis", False)


def test_previous_tape_is_never_inherited(tape, tmp_path):
    profiles.save_evidence(tape, "field-order", evidence("tff"))
    session.set_field_order(tape, "tff")
    next_tape = tmp_path / "Tape-002"
    next_tape.mkdir()
    profiles.save_evidence(next_tape, "field-order", evidence("unknown"))
    decision = session.field_order_for(next_tape)
    assert (decision.order, decision.source, decision.needs_review) == ("unknown", "none", True)


def test_device_profile_stands_in_only_with_a_review_flag(tape):
    device = profiles.DeviceProfile(name="USB-Live2")
    device.record_field_order("bff", 0.9, "analysis")
    profiles.save_evidence(tape, "field-order", evidence("unknown"))
    decision = session.field_order_for(tape, device)
    assert (decision.order, decision.source, decision.needs_review) == ("bff", "device_profile", True)


def test_manual_override_and_return_to_automatic(tape):
    profiles.save_evidence(tape, "field-order", evidence("bff"))
    assert session.set_field_order(tape, "tff", "Camcorder dub").source == "tape_override"
    assert session.field_order_for(tape).order == "tff"
    assert session.set_field_order(tape, None).source == "recording_analysis"


def test_damaged_evidence_is_treated_as_no_evidence(tape):
    profiles.save_evidence(tape, "field-order", {"order": "sideways", "confidence": "very"})
    assert session.field_order_for(tape).order == "unknown"


def test_signal_quality_state_follows_the_timeline(tape):
    assert session.record_signal_quality(tape) == "unknown"
    log = EventLog(timebase="master")
    log.add(QualityEvent("audio_clipping", 5.0, 5.2, "warning"))
    log.save(tape / "evidence" / "signal-events.json")
    assert session.record_signal_quality(tape) == "warnings"
    assert load_session(tape).state.signal_quality == SignalQualityState.WARNINGS


class TestSync:
    np = pytest.importorskip("numpy")

    def measurement(self, offsets, duration=20):
        from capture.calibration.audio_sync import CuePair, measure

        return measure([CuePair(1 + 2 * n, 1 + 2 * n + o / 1000) for n, o in enumerate(offsets)], duration=duration)

    def test_sync_state_changes_only_on_a_real_verdict(self, tape):
        assert load_session(tape).state.physical_sync == PhysicalSyncState.UNVERIFIED
        session.record_sync(tape, self.measurement([5.0, 5.0]))  # Too few cues: evidence, no verdict.
        assert load_session(tape).state.physical_sync == PhysicalSyncState.UNVERIFIED
        session.record_sync(tape, self.measurement([120.0] * 10))
        state = load_session(tape).state
        assert state.physical_sync == PhysicalSyncState.CORRECTION_REQUIRED
        assert "120 ms late" in state.history[-1]["reason"]
        session.record_sync(tape, self.measurement([5.0, 5.0]))
        assert load_session(tape).state.physical_sync == PhysicalSyncState.CORRECTION_REQUIRED
        session.record_sync(tape, self.measurement([10.0] * 10))
        assert load_session(tape).state.physical_sync == PhysicalSyncState.VERIFIED
        assert len(list((tape / "calibration").glob("audio-sync-*.json"))) == 4

    def test_correction_for_derived_copies(self, tape):
        from capture.calibration.audio_sync import SyncCorrection

        assert session.correction_for(tape).is_identity
        session.record_sync(tape, self.measurement([10.0] * 10))  # Inside tolerance: leave copies alone.
        assert session.correction_for(tape).is_identity
        session.record_sync(tape, self.measurement([120.0] * 10))
        assert session.correction_for(tape) == SyncCorrection(120.0, 0.0)
        session.record_sync(tape, self.measurement([10.0] * 10 + [90.0] * 10, duration=40))  # A jump.
        assert session.correction_for(tape).is_identity, "a jump cannot be fixed by one offset"
        overrides = profiles.load_overrides(tape)
        overrides.audio_offset_ms = -25.0
        profiles.save_overrides(tape, overrides)
        assert session.correction_for(tape) == SyncCorrection(-25.0, 0.0)

    def test_loose_recordings_get_evidence_but_no_session_file(self, tmp_path):
        session.record_sync(tmp_path, self.measurement([120.0] * 10))
        assert not (tmp_path / "session.json").exists()
        assert profiles.latest_evidence(tmp_path, "audio-sync")["verdict"] == "correction_required"
