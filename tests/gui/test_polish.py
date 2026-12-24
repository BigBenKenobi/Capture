"""Interface polish: About box, shortcuts, screen-reader names, full-screen preview, contrast."""

import json
import re
from argparse import Namespace

import pytest
from PySide6.QtGui import QImage

import capture
from capture.ui import app_settings, main_window, polish


def test_about_box_names_the_version_licence_and_qt(window, qapp):
    dialog = polish.open_about(window)
    text = dialog.text.text()
    assert f"Capture {capture.__version__}" in text
    assert "GNU General Public License" in text and "version 3" in text and "WITHOUT ANY WARRANTY" in text
    assert "Qt" in text and "Lesser General Public License" in text
    assert "Ctrl+R" in text and polish.GUIDE_URL in text
    dialog.close()


def test_help_menu_entries(window):
    actions = [action.text() for action in window.diagnostics.menu().actions()]
    assert "User guide" in actions and "About Capture" in actions


def test_keyboard_shortcuts_are_bound(window):
    bound = {shortcut.key().toString() for shortcut in window.polish_shortcuts}
    assert {"Ctrl+R", "F11", "F1", "Ctrl+Q", "Ctrl+1", "Ctrl+2", "Ctrl+3"} <= bound
    tabs = window.centralWidget()
    for index in range(tabs.count()):
        assert f"Ctrl+{index + 1}" in tabs.tabToolTip(index)
    documented = {keys for keys, _ in polish.SHORTCUTS}
    assert {"Ctrl+R", "F11", "F1", "Ctrl+Q", "Ctrl+,"} <= documented


def test_tab_shortcut_switches_tabs(window, qapp):
    tabs = window.centralWidget()
    target = next(s for s in window.polish_shortcuts if s.key().toString() == "Ctrl+3")
    target.activated.emit()
    assert tabs.currentIndex() == 2


def test_record_shortcut_starts_but_never_stops(window, monkeypatch):
    calls = []
    monkeypatch.setattr(window.record, "toggle", lambda: calls.append("toggle"))
    window.centralWidget().setCurrentIndex(1)
    assert polish.start_recording(window) is True
    assert calls == ["toggle"] and window.centralWidget().currentWidget() is window.record
    with monkeypatch.context() as patch:
        patch.setattr(window.record, "state", "recording")
        assert polish.start_recording(window) is False
    assert calls == ["toggle"]


def test_every_record_control_has_a_name_for_screen_readers(window):
    record = window.record
    for name in ("tape", "folder", "stop_after", "source", "input", "field", "view", "meter", "button"):
        assert getattr(record, name).accessibleName(), name
    assert record.view.accessibleName() == "Live preview"
    assert record.stats["missing"].accessibleName() == "Missing frames"
    assert window.library.list.accessibleName() == "Recordings"
    assert record.input.toolTip() and record.tape.toolTip()
    assert "test signal" in record.source.toolTip().lower()  # an existing tooltip is kept


def test_full_screen_preview_opens_and_closes(window, qapp):
    image = QImage(64, 48, QImage.Format.Format_RGB888)
    image.fill(0x336699)
    window.record.view.image = image
    preview = polish.toggle_fullscreen_preview(window)
    qapp.processEvents()
    assert preview is not None and preview.isVisible()
    preview.repaint()
    assert polish.toggle_fullscreen_preview(window) is None
    qapp.processEvents()
    assert not preview.isVisible() and not preview.timer.isActive()
    window.record.view.image = None
    empty = polish.toggle_fullscreen_preview(window)
    empty.repaint()  # "No picture" path
    empty.close()


def test_contrast_ratio_matches_known_values():
    assert polish.contrast_ratio("#000000", "#ffffff") == pytest.approx(21.0)
    assert polish.contrast_ratio("#ffffff", "#ffffff") == pytest.approx(1.0)
    assert polish.contrast_ratio("#777777", "#ffffff") == pytest.approx(4.48, abs=0.01)


# Text colour on its background, as used in the theme and the windows. 4.5:1 is WCAG AA for
# ordinary text; disabled controls are exempt.
PAIRS = {
    "body text": ("#e6e6e6", "#17181b"),
    "body text on a panel": ("#e6e6e6", "#202226"),
    "secondary text": ("#9a9ca3", "#17181b"),
    "secondary text on a panel": ("#9a9ca3", "#202226"),
    "hint text": ("#a9abb2", "#17181b"),
    "text in a field": ("#e6e6e6", "#2a2c31"),
    "button text": ("#e6e6e6", "#2f3238"),
    "primary button text": ("#ffffff", main_window.ACCENT),
    "record button text": ("#ffffff", main_window.ACCENT),
    "stop button text": ("#ffffff", "#3a3d44"),
    "selected list item": ("#ffffff", "#3a3d44"),
    "error message": ("#ffb4b0", "#202226"),
    "status: ready": ("#66bb6a", "#202226"),
    "status: note": ("#ffa726", "#202226"),
    "status: needs fixing": ("#ef5350", "#202226"),
    "status: waiting": ("#9a9ca3", "#202226"),
    "preview placeholder": ("#777777", "#000000"),
}


@pytest.mark.parametrize("name", sorted(PAIRS))
def test_text_contrast_meets_wcag_aa(name):
    foreground, background = PAIRS[name]
    assert polish.contrast_ratio(foreground, background) >= 4.5, name


def test_theme_uses_the_checked_accent_for_buttons_with_white_text():
    theme = main_window.THEME
    primary = re.search(r"QPushButton#primary \{ background: (#[0-9a-f]{6})", theme).group(1)
    assert primary == main_window.ACCENT
    assert "QPushButton:focus" in theme  # keyboard focus is visible


def test_recording_settings_are_plain_values_that_fit_in_session_json(window):
    window.store.update({"appearance.keep_display_awake": True, "disk.warning_minutes": 45, "disk.reserve_mib": 1024})
    values = app_settings.recording_settings(window)
    assert values["display_awake"] is True
    assert values["disk_policy"] == {"warning_minutes": 45.0, "critical_minutes": 10.0, "reserve_bytes": 1024**3}
    args = Namespace(output="x")
    for key, value in values.items():
        setattr(args, key, value)
    json.dumps(vars(args))  # the recorder writes its arguments to session.json
    from capture.reliability.disk import DiskPolicy

    assert DiskPolicy(**args.disk_policy).warning_minutes == 45.0


def test_recording_settings_never_block_a_recording(window, monkeypatch):
    monkeypatch.setattr(window.store, "disk_policy", lambda: {"warning_minutes": "nonsense"})
    assert app_settings.recording_settings(window) == {}
    del window.store
    assert app_settings.recording_settings(window) == {}


def test_record_panel_rows_are_not_cut_short(window, qapp):
    """Found on the workstation: "Monitor onl" and "Keep the screen on while recordin"."""
    record = window.record
    qapp.processEvents()
    mode = record.end_of_tape.mode
    for index in range(mode.count()):
        mode.setCurrentIndex(index)
        qapp.processEvents()
        assert mode.width() >= mode.sizeHint().width(), mode.itemText(index)
    assert record.end_of_tape.after.width() >= record.end_of_tape.after.sizeHint().width()
    assert record.display_awake.width() >= record.display_awake.sizeHint().width()


def test_record_panel_grows_with_a_wider_font_but_not_without_limit(window, qapp):
    from capture.ui import main_window

    record = window.record
    font = record.font()
    font.setPointSizeF(font.pointSizeF() * 1.4)
    for widget in (record.end_of_tape.mode, record.end_of_tape.after, record.display_awake):
        widget.setFont(font)
    record.fit_side_panel()
    qapp.processEvents()
    assert main_window.SIDE_PANEL_WIDTH < record.side.width() <= main_window.SIDE_PANEL_WIDEST
    assert record.end_of_tape.mode.width() >= record.end_of_tape.mode.sizeHint().width()


def test_the_window_fits_a_small_laptop_screen(window, qapp):
    tabs = window.centralWidget()
    assert window.minimumSizeHint().width() <= 900 and window.minimumSizeHint().height() <= 560
    window.resize(1024, 600)
    qapp.processEvents()
    assert (window.width(), window.height()) == (1024, 600), "it used to refuse anything under about 1300 x 800"
    for index in range(tabs.count()):
        tabs.setCurrentIndex(index)
        assert tabs.currentWidget() is tabs.page(index), "callers still see the pages, not the scroll areas"
    tabs.setCurrentWidget(window.library)
    assert tabs.currentWidget() is window.library and tabs.currentIndex() == 2


def test_the_device_label_is_hidden_with_its_row_and_copies_are_not_automatic_at_first(window):
    record = window.record
    record.source.setCurrentIndex(record.source.findData("synthetic"))
    assert not record.form.isRowVisible(record.device_row), "no bare 'Device' label beside nothing"
    assert window.settings.value("auto_convert", None) in (None, "false")
