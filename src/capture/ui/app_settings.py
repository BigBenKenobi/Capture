"""Connects the settings store, the Settings window and first-run setup to the main window.

Kept apart from ``main_window`` so that the window itself needs only three short calls:
``install`` when it is built, ``save_window`` when it closes and ``first_run`` at start-up.
"""

from __future__ import annotations

import base64
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from PySide6.QtCore import QByteArray, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QHBoxLayout, QPushButton, QTabWidget, QWidget

from ..settings.store import SettingsError, SettingsStore
from . import polish
from .settings_dialog import SettingsDialog
from .setup_dialog import SetupDialog, setup_needed

log = logging.getLogger("capture.ui.settings")


def _encode(data: QByteArray) -> str:
    return base64.b64encode(bytes(data.data())).decode("ascii")


def _decode(text: str) -> QByteArray:
    return QByteArray(base64.b64decode(text))


def install(window, store: SettingsStore | None = None) -> SettingsStore:
    """Give ``window`` its settings: a Settings button, a setup check and its saved size."""
    store = store if store is not None else SettingsStore.load()
    window.store = store
    for problem in store.problems:
        log.warning("Settings: %s", problem)
    _adopt_existing_folder(window, store)

    tabs = window.centralWidget()
    button = QPushButton("Settings")
    button.setToolTip("Folders, devices, notifications, disk-space warnings and more (Ctrl+,)")
    button.setAccessibleName("Settings")
    button.clicked.connect(lambda: open_settings(window))
    window.settings_button = button
    shortcut = QShortcut(QKeySequence("Ctrl+,"), window)
    shortcut.activated.connect(lambda: open_settings(window))
    window.settings_shortcut = shortcut
    if isinstance(tabs, QTabWidget):
        corner = QWidget()
        row = QHBoxLayout(corner)
        row.setContentsMargins(0, 0, 8, 0)
        row.addWidget(button)
        existing = getattr(window, "diagnostics", None)
        if existing is not None:
            tabs.setCornerWidget(None, Qt.Corner.TopRightCorner)  # release it before moving it
            row.addWidget(existing)
            existing.show()
            existing.menu().addSeparator()
            existing.menu().addAction("Check this computer…", lambda: open_setup(window))
            existing.menu().addAction("Check recordings not yet checked", lambda: check_pending(window))
        tabs.setCornerWidget(corner, Qt.Corner.TopRightCorner)

    polish.apply(window)
    apply_all(window)

    if store.get("window.remember"):
        geometry = store.get("window.geometry")
        if geometry:
            window.restoreGeometry(_decode(geometry))
        if isinstance(tabs, QTabWidget) and 0 <= store.get("window.last_tab") < tabs.count():
            tabs.setCurrentIndex(store.get("window.last_tab"))
    return store


def recording_settings(window) -> dict:
    """The settings a new recording uses: display wake and the disk-space thresholds.

    Returns keyword values for the recorder; empty when the window has no settings store, so
    recording never depends on settings being readable.
    """
    store: SettingsStore | None = getattr(window, "store", None)
    if store is None:
        return {}
    try:
        from ..reliability.disk import DiskPolicy

        policy = store.disk_policy()
        DiskPolicy(**policy)  # refuse here, not in the recorder, if the values do not fit
        # Plain values only: the recorder saves its arguments in session.json.
        return {"display_awake": bool(store.get("appearance.keep_display_awake")), "disk_policy": policy}
    except Exception as error:  # a settings problem must never stop a recording from starting
        log.warning("Recording settings could not be applied, using defaults: %s", error)
        return {}


def value(widget, key: str, default: Any = None) -> Any:
    """One setting, read from the window ``widget`` sits in; ``default`` when there is no store."""
    try:
        store = getattr(widget.window(), "store", None)
        return default if store is None else store.get(key)
    except Exception as error:  # a settings problem must never get in the way of the feature asking
        log.warning("Setting %s could not be read: %s", key, error)
        return default


def apply_all(window) -> None:
    """Hand every stored choice to the part of the app that acts on it."""
    for step in (apply_notifications, apply_background, apply_defaults, apply_recheck):
        try:
            step(window)
        except Exception:  # one unreadable setting must not stop the others, or the window
            log.exception("%s failed", step.__name__)


def apply_background(window) -> None:
    """Background-check limits: how many at once, and when to pause while recording."""
    checks = getattr(getattr(window, "record", None), "checks", None)
    if checks is None:
        return
    from ..reliability.workload import WorkloadPolicy

    policy = WorkloadPolicy(**window.store.workload_policy())
    checks.governor.policy = policy
    conversions = getattr(window, "conversion_governor", None)
    if conversions is not None:  # the same load limit decides when conversions pause for a recording
        conversions.policy = policy


def apply_defaults(window) -> None:
    """Default device, input, backup folder and restoration preset.

    A default never overrides what the person has since picked in the window itself: the
    device and profile they chose there are remembered separately and win.
    """
    store: SettingsStore = window.store
    record = getattr(window, "record", None)
    if record is not None:
        wanted = (store.get("devices.video"), store.get("devices.audio"), store.get("devices.video_input"))
        if wanted != getattr(window, "_devices_applied", None):
            previous = (record.default_device, record.default_audio)
            record.default_device, record.default_audio = wanted[:2]
            index = record.input.findData(wanted[2])
            if not record.busy():  # never touch the device while it is recording
                if index >= 0 and index != record.input.currentIndex():
                    record.input.setCurrentIndex(index)  # restarts the preview itself
                elif previous != wanted[:2]:
                    record.restart_idle()
            window._devices_applied = wanted
    backup = store.get("folders.backup")
    if backup and hasattr(window, "settings") and backup != getattr(window, "_backup_applied", None):
        window.settings.setValue("backup_root", str(store.backup_folder()))
        window._backup_applied = backup
    convert = getattr(window, "convert", None)
    preset = store.get("conversion.default_preset")
    if convert is not None and preset and preset != getattr(window, "_preset_applied", None):
        index = convert.preset.findData(preset)
        if index >= 0:
            convert.preset.setCurrentIndex(index)
            convert.apply_preset()
        else:
            log.info("The default restoration preset %r is not among the saved presets.", preset)
        window._preset_applied = preset


RECHECK_NOTIFY_EVERY_DAYS = 7


def apply_recheck(window) -> None:
    """How long a stored recording may go unchecked before the Library reminds."""
    recheck = getattr(getattr(window, "library", None), "recheck", None)
    if recheck is None:
        return
    if not getattr(recheck, "_announcing", False):
        recheck.found.connect(lambda count: announce_recheck(window, count))
        recheck._announcing = True
    recheck.set_days(int(window.store.get("verification.recheck_days")))


def announce_recheck(window, count: int) -> bool:
    """A desktop notification that recordings are due, at most once a week. True when sent."""
    if count <= 0:
        return False
    store: SettingsStore = window.store
    now = datetime.now(UTC)
    try:
        previous = datetime.fromisoformat(store.get("verification.recheck_reminded_at") or "")
        if now - previous < timedelta(days=RECHECK_NOTIFY_EVERY_DAYS):
            return False
    except (ValueError, TypeError):
        pass  # never reminded, or an unreadable date: remind now
    from ..notifications import Event

    due = window.library.recheck.due
    one = due[0].path.name if count == 1 and due else None
    detail = None if one else f"{count} recordings are due."
    sent = window.notifier.notify(Event.RECHECK_DUE, tape=one, detail=detail)
    if sent.suppressed:
        return False
    try:
        store.set("verification.recheck_reminded_at", now.isoformat(timespec="seconds"))
        store.save()
    except (SettingsError, OSError) as error:
        log.warning("The reminder date could not be saved: %s", error)
    return True


def check_pending(window) -> int:
    """Queue the check for every recording with a finished master that has not been checked yet.

    That includes recordings that were interrupted (device unplugged, Capture closed or crashed)
    but whose master file is whole."""
    record = window.record
    from ..recovery import scan_library

    waiting = [
        finding
        for finding in scan_library(record.root)
        if getattr(finding, "needs_check", finding.status == "verification_pending")
    ]
    for finding in waiting:
        record.checks.add(finding.path)
    return len(waiting)


def apply_notifications(window) -> None:
    """Hand the notification choices from Settings to the window's notifier."""
    notifier = getattr(window, "notifier", None)
    if notifier is None:
        return
    from ..notifications import NotificationSettings

    notifier.settings = NotificationSettings.from_dict(window.store.notification_settings())


def _adopt_existing_folder(window, store: SettingsStore) -> None:
    """The capture folder chosen before the settings file existed stays the capture folder."""
    chosen = window.settings.value("output_root") if hasattr(window, "settings") else None
    if store.is_default("folders.capture") and chosen:
        try:
            store.set("folders.capture", str(chosen))
        except SettingsError:
            return
    elif not store.is_default("folders.capture"):
        _use_folder(window, store.capture_folder())


def _use_folder(window, folder: Path) -> bool:
    """Point the Record tab and Library at ``folder``. Never while a recording is running."""
    record = window.record
    if Path(record.root) == folder:
        return True
    if record.busy():
        return False
    record.root = folder
    window.settings.setValue("output_root", str(folder))
    record.show_folder()
    record.refresh_disk()
    window.library.refresh()
    return True


def open_settings(window) -> bool:
    """Show the Settings window. Returns True when the person saved changes."""
    store: SettingsStore = window.store
    # The Record tab's own folder button may have changed the folder since the store was read.
    current = str(window.record.root)
    if store.get("folders.capture") != current and Path(current) != store.capture_folder():
        try:
            store.set("folders.capture", current)
        except SettingsError:
            pass
    dialog = SettingsDialog(store, window)
    window.settings_dialog = dialog
    try:
        if dialog.exec() != SettingsDialog.DialogCode.Accepted:
            store.reload()
            return False
    finally:
        window.settings_dialog = None
        dialog.deleteLater()
    if not _use_folder(window, store.capture_folder()):
        log.info("The new capture folder takes effect when the current recording has finished.")
        QTimer.singleShot(5000, lambda: _retry_folder(window))
    apply_all(window)
    log.info("Settings saved")
    return True


def _retry_folder(window) -> None:
    if not _use_folder(window, window.store.capture_folder()):
        QTimer.singleShot(5000, lambda: _retry_folder(window))


def open_setup(window, *, modal: bool = True) -> SetupDialog:
    dialog = SetupDialog(window.store, window, folder=window.record.root)
    window.setup_dialog = dialog
    if modal:
        dialog.exec()
        window.setup_dialog = None
        dialog.deleteLater()
    else:
        dialog.show()
    return dialog


def first_run(window) -> SetupDialog | None:
    """Show setup the first time Capture is started; afterwards it is in the Diagnostics menu."""
    if not setup_needed(window.store):
        return None
    return open_setup(window, modal=False)


def save_window(window) -> None:
    """Remember the window's size, position and tab. A failure here never blocks closing."""
    store: SettingsStore | None = getattr(window, "store", None)
    if store is None:
        return
    try:
        if store.get("window.remember"):
            tabs = window.centralWidget()
            values = {"window.geometry": _encode(window.saveGeometry())}
            if isinstance(tabs, QTabWidget):
                values["window.last_tab"] = tabs.currentIndex()
            store.update(values)
        else:
            store.reset("window.geometry")
        store.save()
    except (SettingsError, OSError) as error:
        log.warning("The window layout could not be saved: %s", error)
