"""Provenance and checksum hooks around a capture, with a hand-made session folder."""

import json
from argparse import Namespace

import pytest

from capture import archive, provenance
from capture.archive import cli
from capture.metadata.session import load_session
from capture.metadata.states import ArchiveState, IntegrityState
from capture.recording import lifecycle, preservation

COMMAND = ["ffmpeg", "-f", "lavfi", "-i", "testsrc", "-c:v", "ffv1", "-pix_fmt", "yuv422p", "master.mkv"]
ORIGIN = 1797900000.0


@pytest.fixture
def session(tmp_path):
    folder = tmp_path / "library" / "Tape-001"
    folder.mkdir(parents=True)
    lifecycle_document = lifecycle.new_session_document({"arguments": {}, "command": COMMAND, "synthetic": True})
    (folder / "session.json").write_text(json.dumps(lifecycle_document))
    return folder


def arguments(folder):
    return Namespace(output=folder, synthetic=True, video=None, audio=None, input=0, field_order="bff", duration=5.0)


def finish(folder, report):
    (folder / "master.mkv").write_bytes(b"master content")
    (folder / "source.framehash").write_text("hashes\n")
    lifecycle.recording_finished(folder, report, 5.0)
    lifecycle.checking_finished(folder, report)


REPORT = {
    "automatic_checks": "pass",
    "errors": [],
    "clean_exit": True,
    "duration_completed": True,
    "capture_seconds": 5.0,
    "elapsed_seconds": 5.5,
    "stalls": [],
    "capture_warnings": ["[alsa] xrun"],
}


def test_provenance_is_saved_before_recording_and_completed_after(session):
    assert preservation.capture_started(session, COMMAND, arguments(session), ORIGIN) is None
    early = provenance.read_provenance(session)
    assert early["started_at"] == "2026-12-22T00:40:00.000+00:00"
    assert early["ended_at"] is None  # An interrupted capture keeps this much.
    assert early["command"] == COMMAND
    assert early["capture_device"] == {"synthetic": True, "video": None, "audio": None}
    assert early["extra_settings"] == {"field_order": "bff", "duration": 5.0}
    assert early["application"]["version"]

    finish(session, REPORT)
    assert preservation.capture_checked(session, REPORT, ORIGIN) == []
    done = provenance.read_provenance(session)
    assert done["ended_at"] == "2026-12-22T00:40:05.500+00:00"
    assert done["warnings"] == ["[alsa] xrun"]
    assert done["verification"]["automatic_checks"] == "pass"


def test_master_is_checksummed_after_the_check(session):
    preservation.capture_started(session, COMMAND, arguments(session), ORIGIN)
    finish(session, REPORT)
    before = load_session(session).state
    assert preservation.capture_checked(session, REPORT, ORIGIN) == []
    assert set(archive.read_manifest(session)) == {"master.mkv", "source.framehash"}
    assert archive.verify_session(session).passed
    # Checksums are separate from the capture audit: they change none of the stored states.
    state = load_session(session).state
    assert state == before
    assert state.archive is ArchiveState.LOCAL_ONLY


def test_failed_capture_audit_still_gets_checksums(session):
    preservation.capture_started(session, COMMAND, arguments(session), ORIGIN)
    report = {**REPORT, "automatic_checks": "fail", "errors": ["Decoded master differs from the input audit."]}
    finish(session, report)
    assert preservation.capture_checked(session, report, ORIGIN) == []
    assert load_session(session).state.integrity is IntegrityState.FAILED
    assert "master.mkv" in archive.read_manifest(session)
    assert provenance.read_provenance(session)["verification"]["errors"] == report["errors"]


def test_recording_in_progress_is_not_checksummed(session):
    (session / "master.mkv").write_bytes(b"still growing")
    warnings = preservation.capture_checked(session, REPORT, ORIGIN)
    assert any("not marked as finished" in warning for warning in warnings)
    assert not (session / "manifest.sha256").exists()


def test_problems_come_back_as_warnings_never_exceptions(session, monkeypatch):
    finish(session, REPORT)
    (session / "master.mkv").unlink()
    warnings = preservation.capture_checked(session, REPORT, ORIGIN)  # No provenance, no master.
    assert len(warnings) == 2
    assert "provenance" in warnings[0] and "nothing to checksum" in warnings[1]

    def broken(*_, **__):
        raise OSError("disk went away")

    monkeypatch.setattr(provenance, "write_provenance", broken)
    assert "disk went away" in preservation.capture_started(session, COMMAND, arguments(session), ORIGIN)


def test_damaged_provenance_is_not_overwritten(session):
    finish(session, REPORT)
    (session / "provenance.json").write_text("{ truncated")
    warnings = preservation.capture_checked(session, REPORT, ORIGIN)
    assert "provenance" in warnings[0]
    assert (session / "provenance.json").read_text() == "{ truncated"


def test_backup_and_later_checks_update_the_stored_archive_state(session, tmp_path, capsys):
    finish(session, REPORT)
    preservation.capture_checked(session, REPORT, ORIGIN)
    drive = tmp_path / "drive"
    drive.mkdir()
    assert cli.main(["backup", str(session), "--to", str(drive)]) == 0
    assert load_session(session).state.archive is ArchiveState.VERIFIED
    # The backup's own session.json carries the same state.
    assert load_session(drive / "Tape-001").state.archive is ArchiveState.VERIFIED

    copy = drive / "Tape-001" / "master.mkv"
    copy.write_bytes(b"MASTER CONTENT")
    assert cli.main(["verify", str(session), "--backup", str(drive)]) == 1
    state = load_session(session).state
    assert state.archive is ArchiveState.VERIFICATION_FAILED
    assert [entry["to"] for entry in state.history if entry["field"] == "archive"] == [
        "verified",
        "verification_failed",
    ]
    assert archive.verify_session(session).passed  # The original is untouched.


def test_failed_backup_attempt_is_stored_as_pending(session, tmp_path, capsys):
    finish(session, REPORT)
    preservation.capture_checked(session, REPORT, ORIGIN)
    assert cli.main(["backup", str(session), "--to", str(tmp_path / "unplugged")]) == 2
    assert load_session(session).state.archive is ArchiveState.BACKUP_PENDING


def test_folder_without_session_record_is_left_alone(tmp_path):
    (tmp_path / "master.mkv").write_bytes(b"x")
    assert preservation.sync_archive_state(tmp_path) is None
    assert not (tmp_path / "session.json").exists()
