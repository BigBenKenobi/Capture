"""The user's settings: one versioned JSON file, written atomically.

The file lives in the per-user configuration folder (``~/.config/capture/settings.json``),
never inside a recording folder and never inside the installed package, so installing,
upgrading or removing Capture leaves both settings and recordings alone.

Rules the store keeps:

* Opening settings never fails. A missing file means defaults; a damaged file is set aside
  under a new name (never deleted) and defaults are used; a single bad value falls back to
  its default and is reported in ``problems``.
* A value is checked when it is set, so nothing invalid is ever written.
* Keys this version does not know are carried through untouched, so going back to an older
  Capture does not lose what a newer one saved.
* Nothing here imports Qt. The window reads and writes through this module.
"""

from __future__ import annotations

import base64
import binascii
import copy
import json
import os
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..metadata.atomic import write_json_atomic
from .paths import config_dir

SCHEMA = "capture.settings"
SCHEMA_VERSION = 1
FILE_NAME = "settings.json"

# Notification events, the same identifiers as capture.notifications.Event.
NOTIFICATION_EVENTS = (
    "recording_completed",
    "recording_interrupted",
    "verification_completed",
    "verification_failed",
    "conversion_completed",
    "backup_completed",
    "low_disk_space",
    "signal_loss",
)

VIDEO_STANDARDS = ("PAL",)  # the only standard verified on hardware; see the plan, 5.8
VERIFY_MODES = ("automatic", "ask", "postpone")
THEMES = ("dark", "system")


class SettingsError(ValueError):
    """A value that cannot be stored, with a sentence fit to show to the person."""


Check = Callable[[Any], Any]


def _boolean(value: Any) -> bool:
    if not isinstance(value, bool):
        raise SettingsError("must be on or off")
    return value


def _number(minimum: float, maximum: float, *, whole: bool = False) -> Check:
    def check(value: Any) -> Any:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SettingsError("must be a number")
        if value != value or not minimum <= value <= maximum:  # value != value catches NaN
            raise SettingsError(f"must be between {minimum:g} and {maximum:g}")
        if whole:
            if int(value) != value:
                raise SettingsError("must be a whole number")
            return int(value)
        return float(value)

    return check


def _choice(*allowed: str) -> Check:
    def check(value: Any) -> str:
        if value not in allowed:
            raise SettingsError("must be one of: " + ", ".join(allowed))
        return str(value)

    return check


def _text(value: Any) -> str:
    if not isinstance(value, str) or "\x00" in value or len(value) > 4096:
        raise SettingsError("must be text")
    return value


def _optional(check: Check) -> Check:
    return lambda value: None if value is None else check(value)


def _folder(value: Any) -> str:
    text = _text(value).strip()
    if not text:
        raise SettingsError("must be a folder")
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise SettingsError("must be a full path, such as /home/you/Videos/Capture")
    return str(path)


def _bytes_base64(value: Any) -> str:
    text = _text(value)
    try:
        base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as error:
        raise SettingsError("is not valid saved window data") from error
    return text


@dataclass(frozen=True)
class Setting:
    key: str
    default: Any
    check: Check
    label: str
    help: str = ""
    # Machine-specific values (window placement) are left out of exports by default.
    portable: bool = True


def _settings() -> list[Setting]:
    items = [
        # 6.1 folders
        Setting(
            "folders.capture",
            None,
            _optional(_folder),
            "Default capture folder",
            "Where new recordings are saved. Empty means the standard folder (Videos/Capture).",
        ),
        Setting(
            "folders.backup",
            None,
            _optional(_folder),
            "Default backup folder",
            "Where verified backup copies go, ideally on a different drive.",
        ),
        # 6.1 devices. Empty means: find the supported device when the app starts.
        Setting(
            "devices.video",
            None,
            _optional(_text),
            "Default capture device",
            "The video capture device, for example a /dev/v4l/by-id/ path. Empty finds the USB-Live2.",
        ),
        Setting(
            "devices.audio",
            None,
            _optional(_text),
            "Default audio device",
            "The ALSA capture device, for example hw:CARD=Live2,DEV=0. Empty finds the USB-Live2.",
        ),
        Setting(
            "devices.video_input",
            0,
            _number(0, 15, whole=True),
            "Default video input",
            "Input number on the capture device. 0 is composite on the USB-Live2.",
        ),
        Setting("devices.video_standard", "PAL", _choice(*VIDEO_STANDARDS), "Default video standard"),
        # 6.1 conversion
        Setting(
            "conversion.default_preset",
            None,
            _optional(_text),
            "Default conversion preset",
            "The preset the Convert tab starts with. Empty uses the recommended preset.",
        ),
        # 6.1 verification preferences
        Setting(
            "verification.after_recording",
            "automatic",
            _choice(*VERIFY_MODES),
            "Check a recording when it finishes",
            "automatic checks straight away, ask offers the choice, postpone leaves it marked as not yet checked.",
        ),
        Setting(
            "verification.checksum_after_recording",
            True,
            _boolean,
            "Write archival checksums when a recording finishes",
        ),
        Setting(
            "verification.recheck_reminder_days",
            180,
            _number(0, 3650, whole=True),
            "Remind me to re-check stored recordings after this many days",
            "0 turns the reminder off.",
        ),
        # 6.1 notifications (the shape capture.notifications.NotificationSettings reads)
        Setting("notifications.desktop", True, _boolean, "Show desktop notifications"),
        Setting("notifications.sound", False, _boolean, "Play a sound with notifications"),
        Setting(
            "notifications.repeat_interval_seconds",
            300.0,
            _number(0, 86400),
            "Shortest time between repeated warnings, in seconds",
        ),
        # 6.1 disk-space thresholds (the shape capture.reliability.disk.DiskPolicy reads)
        Setting(
            "disk.warning_minutes",
            30.0,
            _number(0, 1440),
            "Warn when less than this many minutes of recording space is left",
        ),
        Setting(
            "disk.critical_minutes",
            10.0,
            _number(0, 1440),
            "Warn urgently when less than this many minutes is left",
        ),
        Setting(
            "disk.reserve_mib",
            512,
            _number(64, 1024 * 1024, whole=True),
            "Space kept free for finishing a recording, in MiB",
            "The recording stops safely before it would use this reserve.",
        ),
        # 6.1 background processing limits (capture.reliability.workload.WorkloadPolicy)
        Setting(
            "background.max_jobs_idle",
            2,
            _number(1, 16, whole=True),
            "Background jobs at once when nothing is recording",
        ),
        Setting(
            "background.max_jobs_recording",
            1,
            _number(0, 16, whole=True),
            "Background jobs at once while recording",
            "0 pauses checking and converting for as long as a recording is running.",
        ),
        Setting(
            "background.load_per_cpu_limit",
            0.85,
            _number(0.1, 4.0),
            "Pause background work above this processor load while recording",
        ),
        # 6.1 calibration profiles
        Setting(
            "calibration.default_profile",
            None,
            _optional(_text),
            "Default calibration profile",
            "The device calibration profile applied to new recordings. Empty means none.",
        ),
        # 6.1 appearance
        Setting("appearance.theme", "dark", _choice(*THEMES), "Theme"),
        Setting(
            "appearance.confirm_before_stopping",
            True,
            _boolean,
            "Ask before stopping a recording early",
        ),
        Setting("appearance.keep_display_awake", False, _boolean, "Keep the display awake while recording"),
        Setting("appearance.monitor_audio", False, _boolean, "Play the incoming sound while recording"),
        # 6.1 window size and position
        Setting("window.remember", True, _boolean, "Remember the window size and position"),
        Setting("window.geometry", None, _optional(_bytes_base64), "Saved window size and position", portable=False),
        Setting("window.state", None, _optional(_bytes_base64), "Saved window layout", portable=False),
        Setting("window.last_tab", 0, _number(0, 32, whole=True), "Tab shown last", portable=False),
        # 6.2 first-run setup: the Capture version whose setup checks were last completed.
        Setting("setup.completed_version", None, _optional(_text), "First-run setup completed", portable=False),
    ]
    items.extend(
        Setting(f"notifications.events.{event}", True, _boolean, f"Notify: {event.replace('_', ' ')}")
        for event in NOTIFICATION_EVENTS
    )
    return items


SETTINGS: dict[str, Setting] = {item.key: item for item in _settings()}


def settings_path() -> Path:
    return config_dir() / FILE_NAME


def _flatten(tree: Any, prefix: str = "") -> Iterator[tuple[str, Any]]:
    """Leaves of a nested dict as dotted keys. A dict stored under a known key is a leaf."""
    for name, value in tree.items():
        key = f"{prefix}{name}"
        if isinstance(value, dict) and key not in SETTINGS:
            yield from _flatten(value, key + ".")
        else:
            yield key, value


def _nest(flat: dict[str, Any]) -> dict[str, Any]:
    tree: dict[str, Any] = {}
    for key in sorted(flat):
        node = tree
        *parents, leaf = key.split(".")
        for parent in parents:
            child = node.setdefault(parent, {})
            if not isinstance(child, dict):  # an unknown key that collides with a group name
                break
            node = child
        else:
            node[leaf] = flat[key]
    return tree


@dataclass(frozen=True)
class ImportResult:
    applied: tuple[str, ...]
    rejected: tuple[tuple[str, str], ...]  # (key, reason)
    unknown: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.rejected

    def summary(self) -> str:
        parts = [f"{len(self.applied)} setting(s) imported"]
        if self.rejected:
            parts.append(f"{len(self.rejected)} not imported because the value is not valid")
        if self.unknown:
            parts.append(f"{len(self.unknown)} not recognised by this version and ignored")
        return "; ".join(parts) + "."


class SettingsStore:
    """Settings in memory, saved to ``path`` on request.

    ``problems`` lists, in plain language, anything that went wrong while loading. The
    store is still fully usable when it is not empty.
    """

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = Path(path) if path is not None else settings_path()
        self.problems: list[str] = []
        self._values: dict[str, Any] = {}
        self._unknown: dict[str, Any] = {}
        self._listeners: list[Callable[[str, Any], None]] = []

    # ------------------------------------------------------------------ loading

    @classmethod
    def load(cls, path: str | os.PathLike[str] | None = None) -> SettingsStore:
        store = cls(path)
        store.reload()
        return store

    def reload(self) -> None:
        self.problems = []
        self._values = {}
        self._unknown = {}
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except (OSError, UnicodeDecodeError) as error:
            self.problems.append(f"The settings file could not be read ({error}). Default settings are in use.")
            return
        try:
            document = json.loads(text)
            if not isinstance(document, dict):
                raise ValueError("not a settings document")
        except ValueError:
            kept = self._set_aside()
            where = f" The damaged file was kept as {kept.name}." if kept else ""
            self.problems.append(f"The settings file was damaged, so default settings are in use.{where}")
            return
        version = document.get("schema_version")
        if isinstance(version, int) and not isinstance(version, bool) and version > SCHEMA_VERSION:
            self.problems.append(
                "These settings were saved by a newer version of Capture. "
                "Settings this version does not know are kept but not used."
            )
        body = document.get("settings")
        if not isinstance(body, dict):
            return
        for key, value in _flatten(body):
            definition = SETTINGS.get(key)
            if definition is None:
                self._unknown[key] = value
                continue
            try:
                self._values[key] = definition.check(value)
            except SettingsError as error:
                self.problems.append(f"{definition.label}: the saved value {error}. The default is in use.")
        self._repair_pairs()

    def _set_aside(self) -> Path | None:
        """Keep a damaged file under a new name so nothing the person had is destroyed."""
        target = self.path.with_name(f"{self.path.name}.damaged-{time.strftime('%Y%m%dT%H%M%S')}")
        counter = 1
        while target.exists():
            counter += 1
            target = target.with_name(f"{target.name.split('~')[0]}~{counter}")
        try:
            os.replace(self.path, target)
        except OSError:
            return None
        return target

    def _repair_pairs(self) -> None:
        if self.get("disk.critical_minutes") > self.get("disk.warning_minutes"):
            self.problems.append(
                "Disk-space thresholds: the urgent warning was set earlier than the first warning. "
                "The defaults are in use."
            )
            self._values.pop("disk.critical_minutes", None)
            self._values.pop("disk.warning_minutes", None)

    # ------------------------------------------------------------------ values

    def get(self, key: str) -> Any:
        definition = SETTINGS[key]
        return copy.deepcopy(self._values.get(key, definition.default))

    def is_default(self, key: str) -> bool:
        return key not in self._values or self._values[key] == SETTINGS[key].default

    def set(self, key: str, value: Any) -> None:
        """Change one setting in memory. Raises SettingsError with a showable reason."""
        self.update({key: value})

    def update(self, values: dict[str, Any]) -> None:
        """Change several settings in memory, all or nothing.

        Raises SettingsError with a showable reason and changes nothing if any value is not
        valid, or if the values would not make sense together.
        """
        checked: dict[str, Any] = {}
        for key, value in values.items():
            definition = SETTINGS.get(key)
            if definition is None:
                raise SettingsError(f"Unknown setting: {key}")
            try:
                checked[key] = definition.check(value)
            except SettingsError as error:
                raise SettingsError(f"{definition.label} {error}.") from error
        candidate = {**self._values, **checked}

        def value_of(name: str) -> Any:
            return candidate.get(name, SETTINGS[name].default)

        if value_of("disk.critical_minutes") > value_of("disk.warning_minutes"):
            raise SettingsError("The urgent disk-space warning cannot come before the first warning.")
        changed = [key for key, value in checked.items() if self.get(key) != value or key not in self._values]
        self._values = candidate
        for key in changed:
            for listener in list(self._listeners):
                listener(key, self.get(key))

    def reset(self, key: str | None = None) -> None:
        """Restore one setting, one group (``"disk"``) or, with no argument, everything."""
        if key is None:
            keys = list(self._values)
        elif key in SETTINGS:
            keys = [key]
        else:
            keys = [name for name in self._values if name.startswith(key + ".")]
        pair = ("disk.warning_minutes", "disk.critical_minutes")
        if any(name in pair for name in keys):
            keys = list(dict.fromkeys([*keys, *pair]))  # these two only make sense together
        for name in keys:
            if name in self._values:
                del self._values[name]
                for listener in list(self._listeners):
                    listener(name, self.get(name))

    def subscribe(self, listener: Callable[[str, Any], None]) -> None:
        """Call ``listener(key, value)`` after each change."""
        self._listeners.append(listener)

    def group(self, prefix: str) -> dict[str, Any]:
        """Every setting under ``prefix`` as a nested dict, defaults included."""
        flat = {key[len(prefix) + 1 :]: self.get(key) for key in SETTINGS if key.startswith(prefix + ".")}
        return _nest(flat)

    def as_dict(self, *, portable_only: bool = False, include_defaults: bool = True) -> dict[str, Any]:
        flat: dict[str, Any] = {}
        for key, definition in SETTINGS.items():
            if portable_only and not definition.portable:
                continue
            if include_defaults or key in self._values:
                flat[key] = self.get(key)
        return _nest(flat)

    # ------------------------------------------------------------------ saving

    def _document(self, body: dict[str, Any]) -> dict[str, Any]:
        from .. import __version__

        return {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "written_by": __version__, "settings": body}

    def save(self) -> None:
        """Write the settings file atomically. Only values that differ from defaults are stored."""
        flat = {key: value for key, value in self._values.items() if value != SETTINGS[key].default}
        flat.update({key: value for key, value in self._unknown.items() if key not in flat})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, self._document(_nest(flat)))

    def export_to(self, path: str | os.PathLike[str]) -> Path:
        """Write every portable setting, defaults included, to a file that can be imported elsewhere.

        Refuses to replace an existing file; the caller chooses a new name or removes it first.
        """
        target = Path(path)
        if target.exists():
            raise FileExistsError(f"{target} already exists. Choose a different name.")
        write_json_atomic(target, self._document(self.as_dict(portable_only=True)))
        return target

    def import_from(self, path: str | os.PathLike[str]) -> ImportResult:
        """Apply the valid settings from an exported file. The file is only read.

        Invalid values are skipped and reported; nothing is saved until ``save()``.
        """
        try:
            document = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise SettingsError(f"That file could not be read as Capture settings ({error}).") from error
        if not isinstance(document, dict) or document.get("schema") != SCHEMA:
            raise SettingsError("That file is not a Capture settings export.")
        body = document.get("settings")
        if not isinstance(body, dict):
            raise SettingsError("That file contains no settings.")
        incoming = dict(_flatten(body))
        applied: list[str] = []
        rejected: list[tuple[str, str]] = []
        unknown: list[str] = []
        valid: dict[str, Any] = {}
        for key, value in incoming.items():
            definition = SETTINGS.get(key)
            if definition is None:
                unknown.append(key)
            elif not definition.portable:
                continue
            else:
                try:
                    valid[key] = definition.check(value)
                except SettingsError as error:
                    rejected.append((key, f"{definition.label} {error}"))
        for pair in (("disk.warning_minutes", "disk.critical_minutes"),):
            present: dict[str, Any] = {key: valid.pop(key) for key in pair if key in valid}
            if present:
                try:
                    self.update(present)
                    applied.extend(present)
                except SettingsError as error:
                    rejected.extend((key, str(error)) for key in present)
        for key, value in valid.items():
            self.set(key, value)
            applied.append(key)
        return ImportResult(tuple(sorted(applied)), tuple(rejected), tuple(sorted(unknown)))

    # ------------------------------------------------------------------ conveniences

    def capture_folder(self) -> Path:
        from .paths import default_capture_root

        chosen = self.get("folders.capture")
        return Path(chosen) if chosen else default_capture_root()

    def backup_folder(self) -> Path | None:
        chosen = self.get("folders.backup")
        return Path(chosen) if chosen else None

    def notification_settings(self) -> dict[str, Any]:
        """The dict capture.notifications.NotificationSettings.from_dict expects."""
        return {"schema_version": 1, **self.group("notifications")}

    def disk_policy(self) -> dict[str, Any]:
        """Keyword arguments for capture.reliability.disk.DiskPolicy."""
        return {
            "warning_minutes": self.get("disk.warning_minutes"),
            "critical_minutes": self.get("disk.critical_minutes"),
            "reserve_bytes": self.get("disk.reserve_mib") * 1024 * 1024,
        }

    def workload_policy(self) -> dict[str, Any]:
        """Keyword arguments for capture.reliability.workload.WorkloadPolicy."""
        return self.group("background")
