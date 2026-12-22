"""Session loading: legacy folders, damaged files, and the state stored by new recordings."""

import json

import pytest

from capture.metadata import schema
from capture.metadata.session import load_session, recording_state_from_report, save_state, update_state
from capture.metadata.states import IntegrityState, RecordingState, SignalQualityState
from capture.recording import lifecycle

AUDIT = {"video": {"discontinuities": 0, "end_pts": 60.0}, "audio": {"discontinuities": 0, "end_pts": 60.0}}


def legacy_report(**overrides):
    """A report.json as written at baseline ae43552 (no schema_version, no states)."""
    report = {
        "stalls": [],
        "errors": [],
        "stop": {"reason": "duration reached", "terminated": False, "killed": False},
        "capture_seconds": 60.0,
        "clean_exit": True,
        "master": AUDIT,
        "requested_duration_seconds": 60,
        "duration_completed": True,
        "automatic_checks": "pass",
        "hardware_verified": False,
    }
    report.update(overrides)
    return report


def make_session(folder, *, session=None, report=None, tape=None, master=True):
    folder.mkdir(parents=True, exist_ok=True)
    if master:
        (folder / "master.mkv").write_bytes(b"not a real master")
    for name, document in (("session.json", session), ("report.json", report), ("tape.json", tape)):
        if document is not None:
            (folder / name).write_text(document if isinstance(document, str) else json.dumps(document))
    return folder


def test_legacy_passed_session_loads_as_complete_and_passed_without_being_rewritten(tmp_path):
    folder = make_session(
        tmp_path / "pal-first",
        session={"arguments": {"duration": 60}, "hardware_verified": False},
        report=legacy_report(),
        tape={"tape": "PS2 test", "checks": "pass"},
    )
    before = {path.name: path.read_bytes() for path in folder.iterdir()}
    record = load_session(folder)
    assert (record.state.recording, record.state.integrity) == (RecordingState.COMPLETE, IntegrityState.PASSED)
    assert record.name == "PS2 test"
    assert record.problems == []
    assert not record.state_stored
    assert record.session[schema.SCHEMA_KEY] == 1  # upgraded in memory only
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == before


def test_legacy_early_stop_was_recorded_as_pass_and_now_keeps_both_answers(tmp_path):
    # At baseline the app wrote checks="pass" for an early stop; the report said "incomplete".
    folder = make_session(
        tmp_path / "early",
        session={"arguments": {"duration": 10800}},
        report=legacy_report(
            stop={"reason": "stop button", "terminated": False, "killed": False},
            capture_seconds=1234.5,
            requested_duration_seconds=10800,
            duration_completed=False,
            automatic_checks="incomplete",
        ),
        tape={"tape": "Holiday", "checks": "pass"},
    )
    state = load_session(folder).state
    assert state.recording is RecordingState.STOPPED_EARLY
    assert state.integrity is IntegrityState.PASSED
    assert state.summary() == "Stopped early  ·  Checks passed"


def test_legacy_failed_checks_load_as_failed(tmp_path):
    folder = make_session(
        tmp_path / "bad",
        session={"arguments": {"duration": 0}},
        report=legacy_report(errors=["Decoded master differs from the input audit."], automatic_checks="fail"),
    )
    record = load_session(folder)
    assert record.state.integrity is IntegrityState.FAILED
    assert record.errors == ["Decoded master differs from the input audit."]


@pytest.mark.parametrize(
    "report",
    [
        legacy_report(clean_exit=False),
        legacy_report(stop={"reason": "stop button", "terminated": True, "killed": False}),
        legacy_report(stop={"reason": "master stopped", "terminated": False, "killed": False}),
        legacy_report(stop={"reason": "capture finished", "terminated": False, "killed": False}),
    ],
)
def test_unclean_endings_are_interrupted(tmp_path, report):
    folder = make_session(tmp_path / "s", session={"arguments": {"duration": 0}}, report=report)
    assert load_session(folder).state.recording is RecordingState.INTERRUPTED


def test_session_without_any_report_is_interrupted_and_unverified(tmp_path):
    folder = make_session(tmp_path / "crashed", session={"arguments": {"duration": 0}})
    state = load_session(folder).state
    assert (state.recording, state.integrity) == (RecordingState.INTERRUPTED, IntegrityState.PENDING)


def test_report_written_before_validation_is_pending_not_passed(tmp_path):
    report = legacy_report()
    for key in ("master", "automatic_checks", "duration_completed", "requested_duration_seconds"):
        del report[key]
    folder = make_session(tmp_path / "unchecked", session={"arguments": {"duration": 60}}, report=report)
    state = load_session(folder).state
    assert (state.recording, state.integrity) == (RecordingState.COMPLETE, IntegrityState.PENDING)


def test_verdict_without_audit_evidence_is_inconclusive(tmp_path):
    report = legacy_report(automatic_checks="incomplete")
    del report["master"]
    folder = make_session(tmp_path / "s", session={"arguments": {"duration": 60}}, report=report)
    assert load_session(folder).state.integrity is IntegrityState.INCONCLUSIVE


def test_timestamp_discontinuities_raise_a_signal_warning(tmp_path):
    master = {"video": {"discontinuities": 3}, "audio": {"discontinuities": 0}}
    folder = make_session(tmp_path / "s", session={}, report=legacy_report(master=master, errors=["x"]))
    assert load_session(folder).state.signal_quality is SignalQualityState.WARNINGS


@pytest.mark.parametrize("damaged", ["", "{", "[1, 2]", '{"schema_version": "one"}', "\x00\x00\x00"])
def test_damaged_metadata_never_raises_and_is_reported(tmp_path, damaged):
    folder = make_session(tmp_path / "damaged", session=damaged, report=damaged, tape=damaged)
    record = load_session(folder)
    assert record.name == "damaged"
    assert record.state.integrity is IntegrityState.PENDING
    assert record.state.recording is RecordingState.INTERRUPTED
    assert len(record.problems) == 3
    assert all(name in " ".join(record.problems) for name in ("session.json", "report.json", "tape.json"))


def test_empty_folder_and_missing_master_are_reported(tmp_path):
    record = load_session(make_session(tmp_path / "empty", master=False))
    assert "master.mkv is missing" in record.problems
    assert "session.json is missing" in record.problems
    assert not record.has_master


def test_metadata_from_a_newer_version_is_loaded_and_flagged(tmp_path):
    folder = make_session(
        tmp_path / "future",
        session={"schema_version": 99, "state": {"recording": "complete", "integrity": "passed", "future": 1}},
        report={"schema_version": 99},
    )
    record = load_session(folder)
    assert record.state.integrity is IntegrityState.PASSED
    assert any("newer version" in note for note in record.notes)


def test_new_recording_lifecycle_stores_each_state_separately(tmp_path):
    folder = make_session(tmp_path / "new", session=lifecycle.new_session_document({"arguments": {"duration": 3600}}))
    assert load_session(folder, live=True).state.recording is RecordingState.RECORDING
    report = lifecycle.stamp_report(
        legacy_report(stop={"reason": "stop button"}, capture_seconds=100.0, automatic_checks="incomplete")
    )
    del report["automatic_checks"]
    assert lifecycle.recording_finished(folder, report, 3600) is None
    assert lifecycle.checking_started(folder) is None
    checking = load_session(folder, live=True)
    assert (checking.state.recording, checking.state.integrity) == (
        RecordingState.STOPPED_EARLY,
        IntegrityState.CHECKING,
    )
    report["automatic_checks"] = "incomplete"
    assert lifecycle.checking_finished(folder, report) is None
    record = load_session(folder)
    assert record.state_stored
    assert (record.state.recording, record.state.integrity) == (RecordingState.STOPPED_EARLY, IntegrityState.PASSED)
    assert [entry["to"] for entry in record.state.history] == ["stopped_early", "checking", "passed"]
    stored = json.loads((folder / "session.json").read_text())
    assert stored["schema_version"] == 1
    assert stored["arguments"] == {"duration": 3600}  # the engine's own record is preserved


def test_stale_recording_state_means_the_recorder_died(tmp_path):
    folder = make_session(tmp_path / "stale", session=lifecycle.new_session_document({"arguments": {}}))
    state = load_session(folder).state
    assert state.recording is RecordingState.INTERRUPTED
    assert state.was_interrupted
    # Loading alone does not rewrite the file.
    assert json.loads((folder / "session.json").read_text())["state"]["recording"] == "recording"


def test_unfinished_check_is_pending_not_failed(tmp_path):
    folder = make_session(tmp_path / "s", session=lifecycle.new_session_document({}))
    update_state(folder, recording=RecordingState.COMPLETE, integrity=IntegrityState.CHECKING)
    assert load_session(folder).state.integrity is IntegrityState.PENDING


def test_saving_state_over_a_damaged_session_file_keeps_the_damaged_copy(tmp_path):
    folder = make_session(tmp_path / "s", session='{"arguments": {"duration": 60}, "comm')
    save_state(folder, load_session(folder).state)
    kept = [path for path in folder.iterdir() if path.name.startswith("session.damaged-")]
    assert len(kept) == 1
    assert kept[0].read_text() == '{"arguments": {"duration": 60}, "comm'
    assert load_session(folder).problems == []


def test_lifecycle_reports_a_warning_instead_of_raising(tmp_path):
    missing = tmp_path / "does-not-exist"
    warning = lifecycle.checking_started(missing)
    assert warning and "Could not update the session state" in warning


def test_a_stop_forced_by_low_disk_space_is_an_interruption_not_a_normal_end():
    for reason in ("disk space low", "storage unavailable"):
        report = {"clean_exit": True, "stop": {"reason": reason}, "capture_seconds": 600}
        assert recording_state_from_report(report, 0) is RecordingState.INTERRUPTED
