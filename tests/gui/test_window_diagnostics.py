"""Window start-up, the Diagnostics menu, technical details and crash reporting."""

import logging
import zipfile

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from capture.diagnostics import logs
from capture.ui import main_window


@pytest.fixture
def window(qapp, settings, tmp_path, monkeypatch):
    monkeypatch.setenv("CAPTURE_STATE_DIR", str(tmp_path / "state"))
    # No capture hardware here: the Record tab must settle into its "not found" state.
    monkeypatch.setattr(main_window, "find_devices", lambda: (None, None))
    qapp.setStyleSheet(main_window.theme())
    logs.configure_logging()
    win = main_window.MainWindow(settings)
    logs.install_exception_hooks(win.crash_notifier.crashed.emit)
    win.show()
    qapp.processEvents()
    yield win
    win.record.shutdown()
    win.convert.shutdown()
    if win.crash_dialog is not None:
        win.crash_dialog.close()
    win.close()
    win.deleteLater()
    logs.remove_exception_hooks()
    logger = logging.getLogger(logs.LOGGER)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    qapp.processEvents()


def test_application_starts_with_three_tabs_and_no_device(window, qapp, tmp_path):
    tabs = window.centralWidget()
    names = [tabs.tabText(index) for index in range(tabs.count())]
    assert names[:3] == ["Record", "Convert", "Library"]  # Later milestones add tabs after these.
    assert "Calibrate" in names
    assert window.windowTitle() == "Capture"
    assert window.record.root == tmp_path / "captures"
    qapp.processEvents()
    assert window.record.state == "idle"
    assert not window.record.busy()
    assert window.record.device_label.text() == "USB-Live2 not found"
    assert window.library.list.count() == 0


def test_diagnostics_menu_offers_copy_export_and_log_folder(window):
    actions = [action.text() for action in window.diagnostics.menu().actions()]
    assert actions == ["Copy technical details", "Export diagnostic report…", "Open log folder"]


def test_copy_technical_details_puts_versions_on_the_clipboard(window):
    window.copy_technical_details()
    text = QApplication.clipboard().text()
    assert text.startswith("Capture ")
    assert "ffmpeg:" in text


def test_export_diagnostic_report_writes_a_zip(window, tmp_path):
    saved = window.export_report(str(tmp_path / "diagnostics.zip"))
    assert saved == tmp_path / "diagnostics.zip"
    with zipfile.ZipFile(saved) as archive:
        assert "versions.json" in archive.namelist()


def test_export_failure_is_explained_instead_of_raised(window, tmp_path, monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *arguments: shown.append(arguments[2]))
    assert window.export_report(str(tmp_path / "no-such-folder" / "diagnostics.zip")) is None
    assert shown and "could not be saved" in shown[0]


def test_failed_recording_start_explains_itself_and_offers_technical_details(window, qapp, tmp_path):
    record = window.record
    record.output = None
    record.done({"errors": ["Cannot open video device /dev/video0; check its path."], "automatic_checks": "fail"})
    assert "Checks failed" in record.result.text()
    assert "Cannot open video device" in record.result.text()
    assert not record.copy_details.isHidden()
    record.copy_technical_details()
    assert "Cannot open video device /dev/video0" in QApplication.clipboard().text()
    assert record.state == "idle"  # the window is usable again


def test_unhandled_exception_shows_a_dialog_with_copyable_details(window, qapp, tmp_path):
    def broken():
        raise RuntimeError("unexpected failure in a slot")

    try:
        broken()
    except RuntimeError as error:
        logs.report_exception(type(error), error, error.__traceback__)
    qapp.processEvents()
    dialog = window.crash_dialog
    assert dialog is not None and dialog.isVisible()
    assert "unexpected failure in a slot" in dialog.detailedText()
    assert str(tmp_path / "state" / "crashes") in dialog.informativeText()
    copy = next(button for button in dialog.buttons() if button.text() == "Copy technical details")
    copy.click()
    assert "unexpected failure in a slot" in QApplication.clipboard().text()
    assert dialog.isVisible()  # copying does not dismiss the report
    assert len(list((tmp_path / "state" / "crashes").iterdir())) == 1


def test_crash_on_the_recorder_thread_releases_the_window(window, qapp, tmp_path, monkeypatch):
    """An unexpected error while recording must not leave the window stuck in "recording"."""
    from argparse import Namespace

    monkeypatch.setattr(main_window.hardware, "preflight", lambda args: (_ for _ in ()).throw(KeyError("boom")))
    finished = []
    window.record.bridge.finished.connect(finished.append)
    args = Namespace(output=tmp_path / "captures" / "x", synthetic=True, duration=0)
    recorder = main_window.Recorder(args, window.record.bridge)
    recorder.thread.join(timeout=10)
    for _ in range(50):
        qapp.processEvents()
    assert finished and "Unexpected error: KeyError" in finished[0]["errors"][0]
    assert window.crash_dialog is not None
    assert window.record.state == "idle"
