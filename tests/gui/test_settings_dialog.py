"""The Settings window: every setting editable, nothing saved until Save, clear refusals."""

import json

import pytest
from PySide6.QtWidgets import QCheckBox, QComboBox, QDoubleSpinBox, QLineEdit, QMessageBox, QSpinBox

from capture.settings.store import GROUPS, SETTINGS, SettingsStore
from capture.ui.settings_dialog import FolderField, SettingsDialog


@pytest.fixture
def store(tmp_path):
    return SettingsStore.load(tmp_path / "config" / "settings.json")


@pytest.fixture
def dialog(qapp, store):
    dialog = SettingsDialog(store)
    dialog.show()
    qapp.processEvents()
    yield dialog
    dialog.close()
    dialog.deleteLater()
    qapp.processEvents()


def test_every_visible_setting_has_a_labelled_control(dialog):
    visible = {key for key, item in SETTINGS.items() if item.kind != "hidden"}
    assert set(dialog.controls) == visible
    for key, control in dialog.controls.items():
        assert control.accessibleName() == SETTINGS[key].label, key
        expected = {
            "bool": QCheckBox,
            "choice": QComboBox,
            "int": QSpinBox,
            "float": QDoubleSpinBox,
            "folder": FolderField,
            "text": QLineEdit,
        }[SETTINGS[key].kind]
        assert isinstance(control, expected), key
    assert dialog.sections.count() == dialog.pages.count() >= 9
    assert all(item.group in GROUPS for item in SETTINGS.values() if item.kind != "hidden")
    assert "window.geometry" not in dialog.controls


def test_controls_show_the_stored_values(qapp, store):
    store.update({"folders.backup": "/mnt/backup", "notifications.sound": True, "disk.warning_minutes": 45})
    dialog = SettingsDialog(store)
    assert dialog.controls["folders.backup"].edit.text() == "/mnt/backup"
    assert dialog.controls["notifications.sound"].isChecked()
    assert dialog.controls["disk.warning_minutes"].value() == 45
    assert dialog.values()["folders.capture"] is None
    dialog.deleteLater()


def test_save_writes_changes_and_cancel_does_not(qapp, dialog, store):
    dialog.controls["notifications.events.signal_loss"].setChecked(False)
    dialog.controls["folders.capture"].edit.setText("/mnt/tapes")
    dialog.controls["verification.after_recording"].setCurrentIndex(
        dialog.controls["verification.after_recording"].findData("postpone")
    )
    assert not store.path.exists()
    dialog.reject()
    assert not store.path.exists() and store.get("folders.capture") is None

    dialog.save()
    assert dialog.result() == dialog.DialogCode.Accepted
    saved = SettingsStore.load(store.path)
    assert saved.get("folders.capture") == "/mnt/tapes"
    assert saved.get("notifications.events.signal_loss") is False
    assert saved.get("verification.after_recording") == "postpone"


def test_invalid_combination_is_explained_and_nothing_is_saved(qapp, dialog, store):
    dialog.controls["disk.warning_minutes"].setValue(5)
    dialog.controls["disk.critical_minutes"].setValue(20)
    dialog.controls["notifications.sound"].setChecked(True)
    dialog.save()
    assert dialog.isVisible() and dialog.message.isVisible()
    assert "urgent disk-space warning" in dialog.message.text()
    assert dialog.message.property("error") is True
    assert not store.path.exists() and store.get("notifications.sound") is False


def test_relative_folder_is_refused_in_plain_language(dialog, store):
    dialog.controls["folders.capture"].edit.setText("tapes")
    dialog.save()
    assert "full path" in dialog.message.text()
    assert store.get("folders.capture") is None


def test_restore_page_only_touches_that_page_and_needs_save(dialog, store):
    store.update({"notifications.sound": True, "appearance.theme": "system"})
    dialog.load_from_store()
    row = [dialog.sections.item(i).text() for i in range(dialog.sections.count())].index(GROUPS["notifications"])
    dialog.sections.setCurrentRow(row)
    dialog.restore_current_page()
    assert not dialog.controls["notifications.sound"].isChecked()
    assert dialog.controls["appearance.theme"].currentData() == "system"
    assert store.get("notifications.sound") is True  # not saved yet
    assert "Press Save" in dialog.message.text()


def test_restore_everything_asks_first(dialog, store, monkeypatch):
    store.update({"notifications.sound": True})
    dialog.load_from_store()
    monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: QMessageBox.StandardButton.No)
    dialog.restore_everything()
    assert dialog.controls["notifications.sound"].isChecked()
    monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: QMessageBox.StandardButton.Yes)
    dialog.restore_everything()
    assert not dialog.controls["notifications.sound"].isChecked()
    assert dialog.values() == {key: SETTINGS[key].default for key in dialog.controls}


def test_export_then_import_round_trip(qapp, dialog, store, tmp_path):
    dialog.controls["folders.backup"].edit.setText("/mnt/backup")
    exported = dialog.export_settings(str(tmp_path / "export.json"))
    assert json.loads(exported.read_text())["settings"]["folders"]["backup"] == "/mnt/backup"
    assert store.get("folders.backup") is None  # exporting does not save
    assert dialog.export_settings(str(exported)) is None  # never replaces a file without being asked
    assert "already exists" in dialog.message.text()

    other = SettingsDialog(SettingsStore.load(tmp_path / "other" / "settings.json"))
    assert other.import_settings(str(exported))
    assert other.controls["folders.backup"].edit.text() == "/mnt/backup"
    assert "Press Save" in other.message.text()
    assert not other.store.path.exists()
    other.deleteLater()


def test_import_of_something_else_is_refused(dialog, tmp_path):
    wrong = tmp_path / "wrong.json"
    wrong.write_text("{}")
    assert not dialog.import_settings(str(wrong))
    assert "not a Capture settings export" in dialog.message.text()


def test_load_problems_are_shown_when_the_window_opens(qapp, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{ damaged")
    dialog = SettingsDialog(SettingsStore.load(path))
    assert "damaged" in dialog.message.text()
    dialog.deleteLater()


def test_unwritable_settings_file_is_reported_not_raised(dialog, store, monkeypatch):
    def fail():
        raise OSError("Read-only file system")

    monkeypatch.setattr(store, "save", fail)
    dialog.save()
    assert dialog.isVisible() and "could not be saved" in dialog.message.text()
