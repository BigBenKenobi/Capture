"""Offscreen Qt fixtures. The whole folder is skipped when PySide6 is not installed."""

import logging
import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6.QtWidgets", reason="PySide6 is not installed", exc_type=ImportError)


def pytest_collection_modifyitems(items):
    for item in items:
        if "tests/gui/" in item.nodeid.replace(os.sep, "/"):
            item.add_marker(pytest.mark.gui)


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(["capture-tests"])
    app.setApplicationName("Capture")
    yield app


@pytest.fixture(autouse=True)
def _delete_finished_widgets(qapp):
    """Really destroy what a test handed to ``deleteLater()``.

    ``processEvents()`` does not run deferred deletions, so without this every window a test
    built stayed alive for the whole run, and each later ``setStyleSheet`` had to restyle all
    of them: window setup grew from under a second to twenty by the end of the suite.
    """
    from PySide6.QtCore import QCoreApplication, QEvent

    yield
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


@pytest.fixture
def settings(tmp_path):
    """Private settings for one test; never the user's real settings."""
    from PySide6.QtCore import QSettings

    store = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    store.setValue("output_root", str(tmp_path / "captures"))
    store.setValue("auto_convert", "false")
    return store


@pytest.fixture
def wait_until(qapp):
    """``wait_until(condition, timeout=10, message="...")`` runs the Qt event loop until it is true."""

    def wait(condition, timeout=10.0, message="condition"):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            qapp.processEvents()
            if condition():
                return
            time.sleep(0.01)
        raise AssertionError(f"Timed out after {timeout}s waiting for {message}")

    return wait


@pytest.fixture
def make_window(qapp, settings, tmp_path, monkeypatch):
    """Build the main window with private settings, logs and (by default) no capture hardware."""
    from capture.diagnostics import logs
    from capture.ui import main_window

    monkeypatch.setenv("CAPTURE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CAPTURE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("CAPTURE_SOURCE", raising=False)
    monkeypatch.setattr(main_window, "find_devices", lambda: (None, None))
    windows = []

    def build(source=None):
        if source:
            settings.setValue("source", source)
        qapp.setStyleSheet(main_window.theme())
        logs.configure_logging()
        window = main_window.MainWindow(settings)
        logs.install_exception_hooks(window.crash_notifier.crashed.emit)
        window.show()
        qapp.processEvents()
        windows.append(window)
        return window

    yield build
    for window in windows:
        recorder = window.record.recorder
        if recorder is not None:  # a test failed mid-recording: stop cleanly before tearing down
            recorder.stop.request("test teardown")
            recorder.thread.join(timeout=60)
        # After a failure mid-recording the window still believes it is recording, and closing
        # it would open a modal "Recording in progress" box that nothing can answer: say so and move on.
        if window.record.state != "idle":
            print(f"teardown: the Record tab was left in state {window.record.state!r}")
            window.record.state = "idle"
        window.record.shutdown()
        window.convert.shutdown()
        if window.crash_dialog is not None:
            window.crash_dialog.close()
        window.close()
        window.deleteLater()
    logs.remove_exception_hooks()
    logger = logging.getLogger(logs.LOGGER)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    qapp.processEvents()


@pytest.fixture
def window(make_window):
    return make_window()
