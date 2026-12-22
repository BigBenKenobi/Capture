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


# ---------------------------------------------------------------- settings that act


def test_background_limits_reach_the_check_queue(window):
    window.store.update({"background.max_jobs_idle": 4, "background.max_jobs_recording": 0})
    window.store.set("background.load_per_cpu_limit", 0.5)
    app_settings.apply_all(window)
    policy = window.record.checks.governor.policy
    assert (policy.max_jobs_idle, policy.max_jobs_recording, policy.load_per_cpu_limit) == (4, 0, 0.5)
    assert window.conversion_governor.policy.load_per_cpu_limit == 0.5  # conversions pause by the same limit


def test_default_device_is_used_until_one_is_picked_on_the_record_tab(window, monkeypatch):
    from capture.reliability import device as device_guard
    from capture.ui import main_window

    live2 = device_guard.CaptureDevice(
        "USB Live 2", "/dev/video3", "hw:CARD=Audio,DEV=0", {"stable_id": "usb:a"}, "usb"
    )
    other = device_guard.CaptureDevice(
        "Other Grabber", "/dev/video0", "hw:CARD=Grab,DEV=0", {"stable_id": "usb:b"}, "usb"
    )
    monkeypatch.setattr(main_window, "capture_devices", lambda: [live2, other])
    record = window.record
    monkeypatch.setattr(record, "restart_idle", lambda: None)
    window.settings.remove("device_id")
    assert record.select_device() == ("/dev/video3", "hw:CARD=Audio,DEV=0")

    window.store.update({"devices.video": "/dev/video0", "devices.audio": "hw:CARD=Mixer,DEV=0"})
    app_settings.apply_all(window)
    assert record.select_device() == ("/dev/video0", "hw:CARD=Mixer,DEV=0")

    window.settings.setValue("device_id", "usb:a")  # picked on the Record tab: that choice wins
    assert record.select_device()[0] == "/dev/video3"


def test_default_input_backup_folder_and_missing_preset(window, tmp_path, monkeypatch):
    record = window.record
    monkeypatch.setattr(record, "restart_idle", lambda: None)
    other_input = record.input.itemData(record.input.count() - 1)
    window.store.update(
        {
            "devices.video_input": other_input,
            "folders.backup": str(tmp_path / "backups"),
            "conversion.default_preset": "No such preset",
        }
    )
    app_settings.apply_all(window)  # a preset that is not saved is logged, never an error
    assert record.input.currentData() == other_input
    assert window.settings.value("backup_root") == str(tmp_path / "backups")


def test_default_restoration_preset_is_loaded(window):
    convert = window.convert
    convert.presets.save("Family tapes", convert.recipe.video_restoration, convert.recipe.audio_restoration)
    convert.reload_presets()
    window.store.set("conversion.default_preset", "Family tapes")
    app_settings.apply_all(window)
    assert convert.preset.currentData() == "Family tapes"


def test_default_calibration_profile_applies_until_one_is_chosen(window, monkeypatch):
    calibrate = window.calibrate
    monkeypatch.setattr(calibrate.profiles.store, "get", lambda name: f"profile:{name}")
    window.settings.remove("calibration/device_profile")
    assert calibrate.device_profile() is None
    window.store.set("calibration.default_profile", "Deck A")
    assert calibrate.device_profile() == "profile:Deck A"
    window.settings.setValue("calibration/device_profile", "Deck B")
    assert calibrate.device_profile() == "profile:Deck B"


def test_check_after_recording_can_be_automatic_asked_or_postponed(window, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    record = window.record
    assert record.check_now() is True  # the default: checked straight away
    window.store.set("verification.after_recording", "postpone")
    assert record.check_now() is False
    window.store.set("verification.after_recording", "ask")
    for answer, expected in ((QMessageBox.StandardButton.Yes, True), (QMessageBox.StandardButton.No, False)):
        monkeypatch.setattr(QMessageBox, "question", lambda *a, answer=answer, **k: answer)
        assert record.check_now() is expected


def test_postponed_checks_wait_for_the_diagnostics_menu(window, monkeypatch):
    from types import SimpleNamespace

    from capture import recovery
    from capture.ui import main_window

    waiting = [SimpleNamespace(status="verification_pending", path="/tapes/a", needs_recovery=False)]
    monkeypatch.setattr(main_window, "scan_library", lambda root: waiting)
    monkeypatch.setattr(recovery, "scan_library", lambda root: waiting)
    queued = []
    monkeypatch.setattr(window.record.checks, "add", queued.append)
    window.store.set("verification.after_recording", "postpone")
    window.record.find_interrupted()
    assert queued == []  # postponed means postponed, also when the app starts
    actions = {action.text(): action for action in window.diagnostics.menu().actions()}
    actions["Check recordings not yet checked"].trigger()
    assert queued == ["/tapes/a"]
    window.store.set("verification.after_recording", "automatic")
    window.record.find_interrupted()
    assert queued == ["/tapes/a", "/tapes/a"]
