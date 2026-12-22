import pytest

from capture.metadata.states import (
    ArchiveState,
    IntegrityState,
    PhysicalSyncState,
    RecordingState,
    SessionState,
    SignalQualityState,
    StateTransitionError,
)


def test_new_session_starts_recording_unverified_and_local():
    state = SessionState()
    assert state.to_dict() == {
        "recording": "recording",
        "integrity": "pending",
        "signal_quality": "unknown",
        "physical_sync": "unverified",
        "archive": "local_only",
        "history": [],
    }


def test_the_plan_s_state_names_are_all_present():
    assert [s.value for s in RecordingState] == ["recording", "complete", "stopped_early", "interrupted", "recovered"]
    assert [s.value for s in IntegrityState] == ["pending", "checking", "passed", "failed", "inconclusive"]
    assert [s.value for s in SignalQualityState] == ["unknown", "clean", "warnings", "severe_problems"]
    assert [s.value for s in PhysicalSyncState] == ["unverified", "verified", "correction_required"]
    assert [s.value for s in ArchiveState] == [
        "local_only",
        "backup_pending",
        "backed_up",
        "verified",
        "verification_failed",
    ]
    assert all(state.label for kind in (RecordingState, IntegrityState, ArchiveState) for state in kind)


def test_early_stop_can_pass_integrity_and_stays_stopped_early():
    state = SessionState().change(recording=RecordingState.STOPPED_EARLY, reason="stop button")
    state = state.change(integrity=IntegrityState.CHECKING).change(integrity=IntegrityState.PASSED)
    assert state.recording is RecordingState.STOPPED_EARLY
    assert state.integrity is IntegrityState.PASSED
    assert not state.was_interrupted
    assert state.summary() == "Stopped early  ·  Checks passed"


@pytest.mark.parametrize("target", [RecordingState.COMPLETE, RecordingState.STOPPED_EARLY, RecordingState.RECORDING])
def test_interrupted_recording_can_never_be_relabelled_as_clean(target):
    state = SessionState().change(recording=RecordingState.INTERRUPTED)
    with pytest.raises(StateTransitionError):
        state.change(recording=target)
    recovered = state.change(recording=RecordingState.RECOVERED)
    with pytest.raises(StateTransitionError):
        recovered.change(recording=target)


def test_recovered_recording_keeps_its_interruption_history_through_a_round_trip():
    state = SessionState().change(
        recording=RecordingState.INTERRUPTED, reason="ffmpeg crashed", at="2026-12-22T10:00:00"
    )
    state = state.change(recording=RecordingState.RECOVERED, reason="salvaged").change(integrity=IntegrityState.PASSED)
    restored = SessionState.from_dict(state.to_dict())
    assert restored == state
    assert restored.was_interrupted
    assert [entry["to"] for entry in restored.history] == ["interrupted", "recovered", "passed"]
    assert restored.history[0] == {
        "at": "2026-12-22T10:00:00",
        "field": "recording",
        "from": "recording",
        "to": "interrupted",
        "reason": "ffmpeg crashed",
    }


def test_complete_recording_cannot_be_reopened():
    state = SessionState().change(recording=RecordingState.COMPLETE)
    with pytest.raises(StateTransitionError):
        state.change(recording=RecordingState.RECORDING)


def test_states_change_independently():
    state = SessionState().change(recording=RecordingState.COMPLETE, integrity=IntegrityState.FAILED)
    state = state.change(archive=ArchiveState.BACKED_UP, physical_sync=PhysicalSyncState.CORRECTION_REQUIRED)
    assert (state.recording, state.integrity) == (RecordingState.COMPLETE, IntegrityState.FAILED)
    assert state.archive is ArchiveState.BACKED_UP
    assert len(state.history) == 4


def test_unchanged_value_adds_no_history():
    state = SessionState()
    assert state.change(integrity=IntegrityState.PENDING) is state


@pytest.mark.parametrize("damaged", [None, [], "passed", {"integrity": "certainly"}, {"recording": 7, "history": "x"}])
def test_damaged_stored_states_fall_back_to_cautious_defaults(damaged):
    state = SessionState.from_dict(damaged)
    assert state.integrity is IntegrityState.PENDING
    assert state.archive is ArchiveState.LOCAL_ONLY
    assert state.history == ()


def test_unknown_field_is_rejected():
    with pytest.raises(TypeError):
        SessionState().change(colour=IntegrityState.PASSED)
