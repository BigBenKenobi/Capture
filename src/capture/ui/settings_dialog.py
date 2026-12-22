"""The Settings window (plan section 6.1).

Every control is built from the definitions in ``capture.settings.store``, so a setting
added there appears here without further work. Nothing is saved until Save is pressed, and
Save is all or nothing: if any value is not valid, the reason is shown and nothing changes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..settings.store import GROUPS, SETTINGS, Setting, SettingsError, SettingsStore

CHOICE_LABELS = {
    "automatic": "Automatically",
    "ask": "Ask me each time",
    "postpone": "Later (stays marked as not yet checked)",
    "dark": "Dark",
    "system": "Follow the desktop",
}


class FolderField(QWidget):
    """A folder path with a Browse button. Empty means "use the standard folder"."""

    def __init__(self, definition: Setting, placeholder: str) -> None:
        super().__init__()
        self.edit = QLineEdit()
        self.edit.setPlaceholderText(placeholder)
        self.edit.setClearButtonEnabled(True)
        self.edit.setAccessibleName(definition.label)
        self.browse = QPushButton("Browse…")
        self.browse.setAccessibleName(f"Browse for the {definition.label.lower()}")
        self.browse.clicked.connect(self.choose)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.edit, 1)
        row.addWidget(self.browse)
        self.setFocusProxy(self.edit)

    def choose(self) -> None:
        start = self.edit.text() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Choose a folder", start)
        if chosen:
            self.edit.setText(chosen)


class SettingsDialog(QDialog):
    def __init__(self, store: SettingsStore, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.store = store
        self.setWindowTitle("Settings")
        self.setModal(True)
        self.resize(820, 560)
        self.controls: dict[str, QWidget] = {}

        self.sections = QListWidget()
        self.sections.setAccessibleName("Settings sections")
        self.sections.setFixedWidth(210)
        self.pages = QStackedWidget()
        for group, title in GROUPS.items():
            definitions = [item for item in SETTINGS.values() if item.group == group and item.kind != "hidden"]
            if not definitions:
                continue
            self.sections.addItem(title)
            self.pages.addWidget(self._page(title, definitions))
        self.sections.currentRowChanged.connect(self.pages.setCurrentIndex)

        self.message = QLabel()
        self.message.setObjectName("settingsMessage")
        self.message.setWordWrap(True)
        self.message.setAccessibleName("Settings message")
        self.message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.message.hide()

        self.restore_page = QPushButton("Restore this page")
        self.restore_page.setToolTip(
            "Put the settings on this page back to their defaults. Nothing is saved until Save."
        )
        self.restore_page.clicked.connect(self.restore_current_page)
        self.restore_all = QPushButton("Restore all defaults…")
        self.restore_all.clicked.connect(self.restore_everything)
        self.import_button = QPushButton("Import…")
        self.import_button.setToolTip("Load settings saved from this or another computer.")
        self.import_button.clicked.connect(lambda: self.import_settings())
        self.export_button = QPushButton("Export…")
        self.export_button.setToolTip("Save these settings to a file, for a backup or another computer.")
        self.export_button.clicked.connect(lambda: self.export_settings())

        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setObjectName("primary")
        self.buttons.accepted.connect(self.save)
        self.buttons.rejected.connect(self.reject)

        body = QHBoxLayout()
        body.addWidget(self.sections)
        body.addWidget(self.pages, 1)
        tools = QHBoxLayout()
        for button in (self.restore_page, self.restore_all, self.import_button, self.export_button):
            tools.addWidget(button)
        tools.addStretch(1)
        tools.addWidget(self.buttons)
        layout = QVBoxLayout(self)
        layout.addLayout(body, 1)
        layout.addWidget(self.message)
        layout.addLayout(tools)

        self.load_from_store()
        self.sections.setCurrentRow(0)
        if store.problems:
            self.show_message(" ".join(store.problems), error=True)

    # ------------------------------------------------------------------ building

    def _page(self, title: str, definitions: list[Setting]) -> QWidget:
        content = QWidget()
        form = QFormLayout(content)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        form.setVerticalSpacing(12)
        heading = QLabel(title)
        heading.setObjectName("settingsHeading")
        form.addRow(heading)
        for definition in definitions:
            control = self._control(definition)
            self.controls[definition.key] = control
            if definition.help:
                control.setToolTip(definition.help)
            if isinstance(control, QCheckBox):
                form.addRow(control)
            else:
                label = QLabel(definition.label)
                label.setWordWrap(True)
                label.setBuddy(control)
                form.addRow(label, control)
            if definition.help:
                hint = QLabel(definition.help)
                hint.setObjectName("hint")
                hint.setWordWrap(True)
                form.addRow(hint)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(content)
        return scroll

    def _control(self, definition: Setting) -> QWidget:
        control: QWidget
        if definition.kind == "bool":
            control = QCheckBox(definition.label)
        elif definition.kind == "choice":
            control = QComboBox()
            for choice in definition.choices:
                control.addItem(CHOICE_LABELS.get(choice, choice), choice)
        elif definition.kind == "int":
            control = QSpinBox()
            control.setRange(int(definition.minimum), int(definition.maximum))
            if definition.unit:
                control.setSuffix(f" {definition.unit}")
        elif definition.kind == "float":
            control = QDoubleSpinBox()
            control.setRange(definition.minimum, definition.maximum)
            control.setDecimals(2 if definition.maximum <= 10 else 0)
            control.setSingleStep(0.05 if definition.maximum <= 10 else 5)
            if definition.unit:
                control.setSuffix(f" {definition.unit}")
        elif definition.kind == "folder":
            placeholder = "Videos/Capture (standard folder)" if definition.key == "folders.capture" else "Not set"
            control = FolderField(definition, placeholder)
        else:
            control = QLineEdit()
            control.setPlaceholderText("Automatic")
            control.setClearButtonEnabled(True)
        control.setAccessibleName(definition.label)
        if definition.help:
            control.setAccessibleDescription(definition.help)
        return control

    # ------------------------------------------------------------------ values

    def _show(self, key: str, value: Any) -> None:
        control = self.controls[key]
        if isinstance(control, QCheckBox):
            control.setChecked(bool(value))
        elif isinstance(control, QComboBox):
            control.setCurrentIndex(max(0, control.findData(value)))
        elif isinstance(control, (QSpinBox, QDoubleSpinBox)):
            control.setValue(value)
        elif isinstance(control, FolderField):
            control.edit.setText(value or "")
        elif isinstance(control, QLineEdit):
            control.setText(value or "")

    def _read(self, key: str) -> Any:
        control = self.controls[key]
        if isinstance(control, QCheckBox):
            return control.isChecked()
        if isinstance(control, QComboBox):
            return control.currentData()
        if isinstance(control, (QSpinBox, QDoubleSpinBox)):
            return control.value()
        text = control.edit.text() if isinstance(control, FolderField) else control.text()  # type: ignore[attr-defined]
        return text.strip() or None

    def load_from_store(self) -> None:
        for key in self.controls:
            self._show(key, self.store.get(key))

    def values(self) -> dict[str, Any]:
        return {key: self._read(key) for key in self.controls}

    def show_message(self, text: str, *, error: bool = False) -> None:
        self.message.setText(text)
        self.message.setProperty("error", error)
        self.message.style().unpolish(self.message)
        self.message.style().polish(self.message)
        self.message.setVisible(bool(text))

    # ------------------------------------------------------------------ actions

    def save(self) -> None:
        try:
            self.store.update(self.values())
            self.store.save()
        except SettingsError as error:
            self.show_message(str(error), error=True)
            return
        except OSError as error:
            self.show_message(f"The settings could not be saved ({error}). Nothing was changed on disk.", error=True)
            return
        self.accept()

    def _current_group(self) -> str:
        title = self.sections.currentItem().text()
        return next(group for group, name in GROUPS.items() if name == title)

    def restore_current_page(self) -> None:
        group = self._current_group()
        for key in self.controls:
            if SETTINGS[key].group == group:
                self._show(key, SETTINGS[key].default)
        self.show_message(f"{GROUPS[group]} is back to its defaults. Press Save to keep that, or Cancel to undo.")

    def restore_everything(self) -> None:
        answer = QMessageBox.question(
            self,
            "Restore all defaults",
            "Put every setting back to its default?\n\n"
            "Recordings are not affected. Nothing is saved until you press Save.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        for key in self.controls:
            self._show(key, SETTINGS[key].default)
        self.show_message("Every setting is back to its default. Press Save to keep that, or Cancel to undo.")

    def export_settings(self, path: str | None = None) -> Path | None:
        """Export what is on screen, provided it is valid. The stored settings are not changed."""
        snapshot = SettingsStore(self.store.path)
        try:
            snapshot.update(self.values())
        except SettingsError as error:
            self.show_message(str(error), error=True)
            return None
        replace_confirmed = False
        if not path:
            suggested = str(Path.home() / "capture-settings.json")
            path, _ = QFileDialog.getSaveFileName(self, "Export settings", suggested, "Capture settings (*.json)")
            if not path:
                return None
            replace_confirmed = True  # the file dialog asks before replacing an existing file
        target = Path(path)
        try:
            if target.exists() and replace_confirmed:
                target.unlink()
            saved = snapshot.export_to(target)
        except OSError as error:
            self.show_message(f"The settings could not be exported ({error}).", error=True)
            return None
        self.show_message(f"Settings exported to {saved}.")
        return saved

    def import_settings(self, path: str | None = None) -> bool:
        """Load an exported file into the controls. Nothing is saved until Save."""
        if not path:
            path, _ = QFileDialog.getOpenFileName(
                self, "Import settings", str(Path.home()), "Capture settings (*.json)"
            )
            if not path:
                return False
        snapshot = SettingsStore(self.store.path)
        try:
            snapshot.update(self.values())
            result = snapshot.import_from(path)
        except SettingsError as error:
            self.show_message(str(error), error=True)
            return False
        for key in self.controls:
            self._show(key, snapshot.get(key))
        details = "".join(f"\n{reason}." for _, reason in result.rejected)
        self.show_message(f"{result.summary()} Press Save to keep them.{details}", error=not result.ok)
        return True
