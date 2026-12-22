import json
import logging
import sys
import threading
import zipfile

import pytest

from capture import __version__
from capture.diagnostics import logs, report, versions
from capture.recording import lifecycle


@pytest.fixture(autouse=True)
def private_state(tmp_path, monkeypatch):
    """Send logs and crash reports to a temporary folder, and restore the hooks afterwards."""
    monkeypatch.setenv("CAPTURE_STATE_DIR", str(tmp_path / "state"))
    yield tmp_path / "state"
    logs.remove_exception_hooks()
    logger = logging.getLogger(logs.LOGGER)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


def make_session(folder):
    folder.mkdir(parents=True)
    (folder / "master.mkv").write_bytes(b"VIDEO" * 1000)
    (folder / "source.framehash").write_text("hash\n" * 1000)
    (folder / "session.json").write_text(json.dumps(lifecycle.new_session_document({"arguments": {"duration": 0}})))
    (folder / "capture.log").write_text("\n".join(f"line {number}" for number in range(100)) + "\n")
    lifecycle.write_tape(folder, {"tape": "Wedding 1994"})
    failed = {"errors": ["Decoded master differs."], "clean_exit": True, "stop": {"reason": "stop button"}}
    lifecycle.recording_finished(folder, failed, 0)
    lifecycle.checking_finished(folder, dict(failed, automatic_checks="fail"))
    (folder / "report.json").write_text(json.dumps(dict(failed, automatic_checks="fail")))
    return folder


def test_versions_cover_the_application_and_every_dependency():
    found = versions.collect_versions()
    assert found["capture"] == __version__
    assert found["python"] == sys.version.split()[0]
    assert set(found["tools"]) == {"ffmpeg", "ffprobe", "v4l2-ctl", "arecord", "stdbuf"}
    text = versions.describe_versions(found)
    assert f"Capture {__version__}" in text
    assert "ffmpeg:" in text


def test_missing_tools_are_named_not_fatal(monkeypatch):
    monkeypatch.setattr(versions.shutil, "which", lambda name: None)
    text = versions.describe_versions()
    assert "ffmpeg: NOT FOUND" in text


def test_application_log_is_persistent_and_records_versions(private_state):
    path = logs.configure_logging()
    logs.log_startup()
    logging.getLogger("capture.ui").info("Recording started: %s", "tape-1")
    assert path == private_state / "logs" / "capture.log"
    text = path.read_text()
    assert f"Capture {__version__}" in text
    assert "Recording started: tape-1" in text
    # A second start appends to the same file instead of replacing it.
    logs.configure_logging()
    logging.getLogger("capture").info("second run")
    assert "Recording started: tape-1" in path.read_text() and "second run" in path.read_text()


def test_application_log_rotates(private_state, monkeypatch):
    monkeypatch.setattr(logs, "MAX_BYTES", 2000)
    monkeypatch.setattr(logs, "BACKUPS", 2)
    logs.configure_logging()
    for number in range(200):
        logging.getLogger("capture").info("message %s %s", number, "x" * 50)
    names = sorted(path.name for path in (private_state / "logs").iterdir())
    assert names == ["capture.log", "capture.log.1", "capture.log.2"]
    assert all((private_state / "logs" / name).stat().st_size <= 2200 for name in names)


def test_unwritable_log_folder_falls_back_without_raising(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("not a folder")
    monkeypatch.setenv("CAPTURE_STATE_DIR", str(blocker / "state"))
    assert logs.configure_logging() is None
    logging.getLogger("capture").info("still works")
    logs.install_exception_hooks()  # also must not raise


def test_unhandled_exception_is_logged_saved_and_passed_to_the_window(private_state, capsys):
    seen = []
    logs.configure_logging()
    logs.install_exception_hooks(lambda text, path: seen.append((text, path)))
    try:
        raise KeyError("missing stall sample")
    except KeyError as error:
        sys.excepthook(type(error), error, error.__traceback__)
    ((text, path),) = seen
    assert "Unhandled KeyError in main thread" in text
    assert "test_diagnostics.py" in text  # the traceback
    assert f"Capture {__version__}" in text  # versions travel with every report
    assert path.parent == private_state / "crashes" and path.read_text() == text
    assert "Unhandled KeyError" in (private_state / "logs" / "capture.log").read_text()
    assert "Unhandled KeyError" in capsys.readouterr().err


def test_exception_in_a_worker_thread_is_reported(private_state, capsys):
    seen = []
    logs.install_exception_hooks(lambda text, path: seen.append(text))

    def work():
        raise RuntimeError("observer died")

    thread = threading.Thread(target=work, name="observer")
    thread.start()
    thread.join()
    assert len(seen) == 1 and "in thread observer: observer died" in seen[0]
    assert len(list((private_state / "crashes").iterdir())) == 1


def test_failing_crash_listener_does_not_hide_the_report(private_state, capsys):
    def broken(text, path):
        raise ValueError("dialog failed")

    logs.install_exception_hooks(broken)
    sys.excepthook(RuntimeError, RuntimeError("original"), None)
    assert len(list((private_state / "crashes").iterdir())) == 1


def test_fault_handler_is_enabled_for_hard_crashes(private_state):
    import faulthandler

    logs.install_exception_hooks()
    assert faulthandler.is_enabled()
    assert (private_state / "logs" / "fault.log").exists()


def test_technical_details_describe_the_session_and_the_problem(tmp_path):
    logs.configure_logging()
    logging.getLogger("capture.ui").warning("Recording finished with errors")
    session = make_session(tmp_path / "wedding")
    text = report.technical_details(session, error="Decoded master differs.")
    for expected in (
        f"Capture {__version__}",
        "Session: Wedding 1994",
        "Recording: complete",
        "Integrity: failed",
        "Error: Decoded master differs.",
        "Stop reason: stop button",
        "line 99",
        "Recording finished with errors",
    ):
        assert expected in text
    assert "line 10\n" not in text  # only the end of capture.log


def test_technical_details_work_without_a_session_or_log():
    assert f"Capture {__version__}" in report.technical_details()


def test_diagnostic_report_contains_text_evidence_and_never_the_recording(tmp_path, private_state):
    logs.configure_logging()
    logs.log_startup()
    logs.write_crash_report("crash text")
    session = make_session(tmp_path / "wedding")
    (session / "Wedding.convert.json").write_text("{}")
    (session / "Wedding.convert.log").write_text("ffmpeg said no")
    damaged = tmp_path / "damaged"
    damaged.mkdir()
    (damaged / "session.json").write_text("{")
    saved = report.export_diagnostic_report(tmp_path / "report.zip", [session, damaged], note="from a test")
    with zipfile.ZipFile(saved) as archive:
        names = set(archive.namelist())
        assert {"README.txt", "versions.json", "logs/capture.log"} <= names
        assert any(name.startswith("crashes/crash-") for name in names)
        assert {
            "sessions/wedding/summary.txt",
            "sessions/wedding/files.json",
            "sessions/wedding/session.json",
            "sessions/wedding/report.json",
            "sessions/wedding/capture.log",
            "sessions/wedding/Wedding.convert.log",
            "sessions/damaged/summary.txt",
        } <= names
        assert not any(name.endswith((".mkv", ".framehash")) for name in names)
        listing = json.loads(archive.read("sessions/wedding/files.json"))
        assert {"name": "master.mkv", "bytes": 5000} in listing  # listed by size, not copied
        assert "session.json is damaged" in archive.read("sessions/damaged/summary.txt").decode()
        assert json.loads(archive.read("versions.json"))["capture"] == __version__
    assert not list(tmp_path.glob("*.part"))


def test_diagnostic_report_never_overwrites_an_existing_file(tmp_path):
    first = report.export_diagnostic_report(tmp_path / "report.zip")
    second = report.export_diagnostic_report(tmp_path / "report.zip")
    assert first.name == "report.zip" and second.name == "report (2).zip"


def test_large_logs_are_included_as_their_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(report, "MAX_FILE_BYTES", 1000)
    session = make_session(tmp_path / "long")
    (session / "capture.log").write_text("start\n" + "x" * 5000 + "\nend\n")
    with zipfile.ZipFile(report.export_diagnostic_report(tmp_path / "r.zip", [session])) as archive:
        text = archive.read("sessions/long/capture.log").decode()
    assert text.startswith("[... first") and text.endswith("end\n") and "start" not in text
