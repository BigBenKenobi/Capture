"""Offscreen Qt fixtures. The whole folder is skipped when PySide6 is not installed."""

import os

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


@pytest.fixture
def settings(tmp_path):
    """Private settings for one test; never the user's real settings."""
    from PySide6.QtCore import QSettings

    store = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    store.setValue("output_root", str(tmp_path / "captures"))
    return store


def wait_until(qapp, condition, timeout=10.0, message="condition"):
    """Process Qt events until ``condition()`` is true."""
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError(f"Timed out after {timeout}s waiting for {message}")
