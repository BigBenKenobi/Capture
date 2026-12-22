"""Settings and first-run setup as the main window uses them."""

import base64
from pathlib import Path

from PySide6.QtWidgets import QTabWidget

from capture.settings.store import SettingsStore
from capture.ui import app_settings
from capture.ui.settings_dialog import SettingsDialog


def test_window_has_settings_button_shortcut_and_setup_check(window):
    assert window.settings_button.text() == "Settings"
    assert window.settings_shortcut.key().toString() == "Ctrl+,"
    actions = [action.text() for action in window.diagnostics.menu().actions()]
    assert "Check this computer…" in actions and "Copy technical details" in actions
    assert window.diagnostics.isVisible() and window.settings_button.isVisible()


def test_folder_chosen_before_settings_existed_is_kept(window, tmp_path):
    assert window.record.root == tmp_path / "captures"
    assert window.store.capture_folder() == tmp_path / "captures"
    assert window.store.path == tmp_path / "config" / "settings.json"


def test_saving_settings_moves_the_capture_folder(window, tmp_path, monkeypatch):
    target = tmp_path / "elsewhere"
    (target / "tape-9").mkdir(parents=True)
    (target / "tape-9" / "master.mkv").write_bytes(b"x")

    def accept(dialog):
        dialog.controls["folders.capture"].edit.setText(str(target))
        dialog.controls["notifications.sound"].setChecked(True)
        dialog.save()
        return dialog.result()

    monkeypatch.setattr(SettingsDialog, "exec", accept)
    assert app_settings.open_settings(window) is True
    assert window.record.root == target
    assert window.settings.value("output_root") == str(target)
    assert window.library.list.count() == 1
    saved = SettingsStore.load(window.store.path)
    assert saved.get("notifications.sound") is True and saved.capture_folder() == target


def test_notification_choices_reach_the_notifier(window, monkeypatch):
    from capture.notifications import Event

    assert window.notifier.settings.enabled(Event.SIGNAL_LOSS)

    def accept(dialog):
        dialog.controls["notifications.events.signal_loss"].setChecked(False)
        dialog.controls["notifications.sound"].setChecked(True)
        dialog.save()
        return dialog.result()

    monkeypatch.setattr(SettingsDialog, "exec", accept)
    assert app_settings.open_settings(window) is True
    assert not window.notifier.settings.enabled(Event.SIGNAL_LOSS)
    assert window.notifier.settings.sound is True and window.notifier.settings.enabled(Event.BACKUP_COMPLETED)


def test_cancelling_settings_changes_nothing(window, tmp_path, monkeypatch):
    def cancel(dialog):
        dialog.controls["folders.capture"].edit.setText("/somewhere/else")
        dialog.reject()
        return dialog.result()

    monkeypatch.setattr(SettingsDialog, "exec", cancel)
    assert app_settings.open_settings(window) is False
    assert window.record.root == tmp_path / "captures"
    assert not window.store.path.exists()


def test_capture_folder_is_not_switched_while_recording(window, tmp_path, monkeypatch):
    with monkeypatch.context() as patch:  # undone before the window closes
        patch.setattr(window.record, "busy", lambda: True)
        assert app_settings._use_folder(window, tmp_path / "other") is False
    assert window.record.root == tmp_path / "captures"


def test_window_size_and_tab_are_remembered(make_window, qapp, tmp_path, monkeypatch):
    from capture.ui.main_window import MainWindow

    first = make_window()
    first.centralWidget().setCurrentIndex(2)
    qapp.processEvents()
    expected = bytes(first.saveGeometry().data())
    first.close()
    saved = SettingsStore.load(tmp_path / "config" / "settings.json")
    assert saved.get("window.last_tab") == 2
    assert base64.b64decode(saved.get("window.geometry")) == expected

    # The test screen clamps window sizes, so check what is handed to Qt rather than pixels.
    restored = []
    monkeypatch.setattr(
        MainWindow, "restoreGeometry", lambda self, data: restored.append(bytes(data.data())), raising=False
    )
    second = make_window()
    assert isinstance(second.centralWidget(), QTabWidget) and second.centralWidget().currentIndex() == 2
    assert restored == [expected]


def test_window_size_is_not_remembered_when_switched_off(make_window, qapp, tmp_path):
    window = make_window()
    window.store.set("window.remember", False)
    window.resize(1300, 720)
    window.close()
    assert SettingsStore.load(tmp_path / "config" / "settings.json").get("window.geometry") is None


def test_first_run_shows_setup_once(window, qapp, monkeypatch):
    from capture.firstrun import checks
    from capture.ui import setup_dialog

    monkeypatch.setattr(
        setup_dialog.checks,
        "run_checks",
        lambda folder, **kwargs: [checks.CheckResult("tools", "Required programs", checks.OK, "Installed.")],
    )
    dialog = app_settings.first_run(window)
    assert dialog is not None and dialog.isVisible()
    assert dialog.folder == Path(window.record.root)
    dialog.wait()
    dialog.done_button.click()
    assert app_settings.first_run(window) is None
    dialog.deleteLater()


def test_damaged_settings_do_not_stop_the_window_opening(make_window, tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    (config / "settings.json").write_text("{ not json")
    window = make_window()
    assert window.isVisible() and window.store.problems
    assert list(config.glob("settings.json.damaged-*"))
