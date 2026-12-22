"""Device calibration profiles, per-tape overrides and saved calibration evidence.

A *device profile* records what has been validated for one capture device: how it is
identified, its inputs and capture settings, its field order and its audio timing, with the
date and confidence of each calibration. Profiles live as one JSON file each in the user's
configuration folder and can be exported and imported.

*Session calibration* lives in ``<session>/calibration/``:

- ``field-order-<time>.json`` and ``audio-sync-<time>.json``: evidence from each analysis.
  New files are added; earlier evidence is never replaced.
- ``overrides.json``: the person's choices for this tape only (field order, audio offset,
  rate). Overrides apply to previews and derived copies, never to the master.

This module needs only the standard library.
"""

from __future__ import annotations

import datetime
import json
import os
import re
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from ..events import write_json_atomic

PROFILE_SCHEMA = "capture.device-profile"
OVERRIDE_SCHEMA = "capture.session-calibration-overrides"
SCHEMA_VERSION = 1

FIELD_ORDERS = ("tff", "bff", "unknown")


class ProfileError(ValueError):
    pass


def now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")


def default_profile_folder() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / "capture" / "device-profiles"


@dataclass
class HardwareIdentity:
    """What makes a capture device recognisable again. Empty fields match anything."""

    usb_vendor: str = ""  # e.g. "2040"
    usb_product: str = ""  # e.g. "c220"
    serial: str = ""
    driver: str = ""  # e.g. "em28xx"
    card: str = ""  # Name reported by the driver.
    video_path: str = ""  # Stable path, e.g. /dev/v4l/by-id/…
    audio_device: str = ""  # ALSA identifier.

    def matches(self, other: HardwareIdentity) -> int:
        """0 when this is a different device; otherwise higher for a more specific match."""
        if not (self.usb_vendor and self.usb_product):
            return 0
        if (self.usb_vendor.lower(), self.usb_product.lower()) != (other.usb_vendor.lower(), other.usb_product.lower()):
            return 0
        if self.serial and other.serial:
            return 3 if self.serial == other.serial else 0
        return 2 if self.driver and self.driver == other.driver else 1


@dataclass
class FieldOrderCalibration:
    order: str = "unknown"
    confidence: float | None = None
    method: str = ""  # "analysis", "manual" or "analysis+manual".
    calibrated_at: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class AudioCalibration:
    offset_ms: float | None = None  # Audio cue time minus video cue time; positive: late audio.
    drift_ppm: float | None = None
    condition: str = "unknown"  # constant, drift, discontinuous or unknown.
    confidence: float | None = None
    calibrated_at: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class DeviceProfile:
    name: str
    hardware: HardwareIdentity = field(default_factory=HardwareIdentity)
    video_standard: str = "PAL"
    video_input: str = ""  # e.g. "composite" or the V4L2 input number.
    audio_input: str = ""
    capture_settings: dict[str, Any] = field(default_factory=dict)  # Resolution, pixel format, rates…
    field_order: FieldOrderCalibration = field(default_factory=FieldOrderCalibration)
    audio: AudioCalibration = field(default_factory=AudioCalibration)
    notes: str = ""
    created_at: str = field(default_factory=now)
    updated_at: str = field(default_factory=now)
    extra: dict[str, Any] = field(default_factory=dict, repr=False)  # Fields from newer versions, kept.

    @property
    def calibration_date(self) -> str:
        """The most recent calibration of any kind."""
        return max(self.field_order.calibrated_at, self.audio.calibrated_at)

    @property
    def calibration_confidence(self) -> float | None:
        """The weakest link: a profile is only as trustworthy as its least certain calibration."""
        values = [value for value in (self.field_order.confidence, self.audio.confidence) if value is not None]
        return min(values) if values else None

    @property
    def slug(self) -> str:
        return re.sub(r"[^a-z0-9]+", "-", self.name.lower()).strip("-") or "device"

    def record_field_order(
        self, order: str, confidence: float | None, method: str, evidence: dict[str, Any] | None = None
    ) -> None:
        if order not in FIELD_ORDERS:
            raise ProfileError("Field order must be tff, bff or unknown.")
        self.field_order = FieldOrderCalibration(
            order, confidence if order != "unknown" else None, method, now(), dict(evidence or {})
        )
        self.updated_at = now()

    def record_audio(
        self,
        offset_ms: float | None,
        drift_ppm: float | None,
        condition: str,
        confidence: float | None,
        evidence: dict[str, Any] | None = None,
    ) -> None:
        self.audio = AudioCalibration(offset_ms, drift_ppm, condition, confidence, now(), dict(evidence or {}))
        self.updated_at = now()

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        extra = value.pop("extra")
        return {**extra, "schema": PROFILE_SCHEMA, "schema_version": SCHEMA_VERSION, **value}

    @classmethod
    def from_dict(cls, value: Any) -> DeviceProfile:
        if not isinstance(value, dict) or value.get("schema") != PROFILE_SCHEMA:
            raise ProfileError("This is not a Capture device profile.")
        version = value.get("schema_version")
        if not isinstance(version, int) or version < 1:
            raise ProfileError("The device profile has no valid schema version.")
        if version > SCHEMA_VERSION:
            raise ProfileError(f"This profile was written by a newer version of Capture (schema {version}).")
        if not isinstance(value.get("name"), str) or not value["name"].strip():
            raise ProfileError("The device profile has no name.")

        def part(kind, source):
            source = source if isinstance(source, dict) else {}
            return kind(**{item.name: source[item.name] for item in fields(kind) if item.name in source})

        profile = cls(
            name=value["name"].strip(),
            hardware=part(HardwareIdentity, value.get("hardware")),
            field_order=part(FieldOrderCalibration, value.get("field_order")),
            audio=part(AudioCalibration, value.get("audio")),
        )
        for key in ("video_standard", "video_input", "audio_input", "notes", "created_at", "updated_at"):
            if isinstance(value.get(key), str):
                setattr(profile, key, value[key])
        if isinstance(value.get("capture_settings"), dict):
            profile.capture_settings = dict(value["capture_settings"])
        if profile.field_order.order not in FIELD_ORDERS:
            profile.field_order = FieldOrderCalibration()  # An unreadable claim is not a calibration.
        known = {item.name for item in fields(cls)} | {"schema", "schema_version"}
        profile.extra = {key: item for key, item in value.items() if key not in known}
        return profile


class ProfileStore:
    """Device profiles kept as one JSON file each."""

    def __init__(self, folder: str | os.PathLike | None = None):
        self.folder = Path(folder) if folder is not None else default_profile_folder()
        self.problems: list[str] = []

    def path(self, profile: DeviceProfile) -> Path:
        return self.folder / f"{profile.slug}.json"

    def list(self) -> list[DeviceProfile]:
        """All readable profiles. Damaged files are reported in ``problems`` and left alone."""
        self.problems = []
        profiles = []
        if not self.folder.is_dir():
            return profiles
        for path in sorted(self.folder.glob("*.json")):
            try:
                profiles.append(DeviceProfile.from_dict(json.loads(path.read_text(encoding="utf-8"))))
            except (OSError, ValueError) as error:
                self.problems.append(f"{path.name}: {error}")
        return profiles

    def get(self, name: str) -> DeviceProfile | None:
        return next((profile for profile in self.list() if profile.name == name), None)

    def save(self, profile: DeviceProfile) -> Path:
        path = self.path(profile)
        if path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8")).get("name")
            except (OSError, ValueError, AttributeError):
                existing = None
            if existing is not None and existing != profile.name:
                raise ProfileError(
                    f"A different profile, “{existing}”, already uses the file {path.name}. Rename one of them."
                )
        profile.updated_at = now()
        write_json_atomic(path, profile.to_dict())
        return path

    def delete(self, name: str) -> bool:
        profile = self.get(name)
        if profile is None:
            return False
        self.path(profile).unlink()
        return True

    def find(
        self, hardware: HardwareIdentity, video_input: str | None = None, video_standard: str | None = None
    ) -> DeviceProfile | None:
        """The best profile for a connected device, or None. The same device on another input or
        standard is a different calibration."""
        best, best_score = None, 0
        for profile in self.list():
            score = profile.hardware.matches(hardware)
            if video_input is not None and profile.video_input and profile.video_input != video_input:
                continue
            if video_standard is not None and profile.video_standard.upper() != video_standard.upper():
                continue
            if score > best_score:
                best, best_score = profile, score
        return best

    def export_profile(self, name: str, destination: str | os.PathLike) -> Path:
        profile = self.get(name)
        if profile is None:
            raise ProfileError(f"There is no profile named “{name}”.")
        destination = Path(destination)
        if destination.exists():
            raise ProfileError(f"{destination.name} already exists; choose another name.")
        write_json_atomic(destination, profile.to_dict())
        return destination

    def import_profile(self, source: str | os.PathLike, replace: bool = False) -> DeviceProfile:
        try:
            profile = DeviceProfile.from_dict(json.loads(Path(source).read_text(encoding="utf-8")))
        except OSError as error:
            raise ProfileError(f"The profile file could not be read: {error}") from error
        except ValueError as error:
            raise ProfileError(
                str(error)
                if isinstance(error, ProfileError)
                else "The file is not valid JSON, so it is not a device profile."
            ) from error
        if not replace and (self.get(profile.name) is not None or self.path(profile).exists()):
            raise ProfileError(
                f"A profile named “{profile.name}” already exists. Import it as a replacement "
                "only if you mean to discard the existing calibration."
            )
        self.save(profile)
        return profile


# Per-session overrides and evidence ---------------------------------------------------------


@dataclass
class SessionOverrides:
    """The person's calibration choices for one tape. ``None`` means "no override"."""

    field_order: str | None = None  # "tff" or "bff".
    audio_offset_ms: float | None = None  # Measured error to undo in derived copies; positive: late audio.
    audio_rate_ppm: float | None = None
    capture_settings: dict[str, Any] = field(default_factory=dict)
    note: str = ""
    updated_at: str = ""
    extra: dict[str, Any] = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        extra = value.pop("extra")
        return {**extra, "schema": OVERRIDE_SCHEMA, "schema_version": SCHEMA_VERSION, **value}


def calibration_folder(session: str | os.PathLike) -> Path:
    return Path(session) / "calibration"


def load_overrides(session: str | os.PathLike) -> SessionOverrides:
    """Overrides for a session. A missing or damaged file means no overrides, never a guess."""
    try:
        value = json.loads((calibration_folder(session) / "overrides.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return SessionOverrides()
    if not isinstance(value, dict):
        return SessionOverrides()
    overrides = SessionOverrides()
    if value.get("field_order") in ("tff", "bff"):
        overrides.field_order = value["field_order"]
    for key in ("audio_offset_ms", "audio_rate_ppm"):
        if isinstance(value.get(key), (int, float)) and not isinstance(value.get(key), bool):
            setattr(overrides, key, float(value[key]))
    if isinstance(value.get("capture_settings"), dict):
        overrides.capture_settings = dict(value["capture_settings"])
    for key in ("note", "updated_at"):
        if isinstance(value.get(key), str):
            setattr(overrides, key, value[key])
    known = {item.name for item in fields(SessionOverrides)} | {"schema", "schema_version"}
    overrides.extra = {key: item for key, item in value.items() if key not in known}
    return overrides


def save_overrides(session: str | os.PathLike, overrides: SessionOverrides) -> Path:
    if overrides.field_order not in (None, "tff", "bff"):
        raise ProfileError("A field-order override must be tff or bff; clear it to return to automatic.")
    overrides.updated_at = now()
    path = calibration_folder(session) / "overrides.json"
    write_json_atomic(path, overrides.to_dict())
    return path


def save_evidence(session: str | os.PathLike, kind: str, document: dict[str, Any]) -> Path:
    """Add a calibration evidence file (``kind`` is ``field-order`` or ``audio-sync``).

    Each save is a new timestamped file; nothing earlier is replaced.
    """
    if kind not in ("field-order", "audio-sync"):
        raise ValueError("kind must be field-order or audio-sync")
    folder = calibration_folder(session)
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    path = folder / f"{kind}-{stamp}.json"
    counter = 1
    while path.exists():
        counter += 1
        path = folder / f"{kind}-{stamp}-{counter}.json"
    write_json_atomic(path, document)
    return path


def latest_evidence(session: str | os.PathLike, kind: str) -> dict[str, Any] | None:
    """The most recent readable evidence of a kind, or None."""

    def age(path):
        match = re.fullmatch(rf"{kind}-(\d{{8}}T\d{{6}}Z)(?:-(\d+))?", path.stem)
        return (match.group(1), int(match.group(2) or 1)) if match else ("", 0)

    for path in sorted(calibration_folder(session).glob(f"{kind}-*.json"), key=age, reverse=True):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(value, dict):
            return value
    return None


def describe_capture(session: str | os.PathLike) -> dict[str, Any]:
    """What a session's ``provenance.json`` says about the device and settings that recorded it.

    Returns ``hardware`` (a ``HardwareIdentity``), ``video_standard``, ``video_input``,
    ``audio_input`` and ``capture_settings``, each empty when the record is missing, damaged
    or silent on the point. Nothing is guessed.
    """
    result: dict[str, Any] = {
        "hardware": HardwareIdentity(),
        "video_standard": "",
        "video_input": "",
        "audio_input": "",
        "capture_settings": {},
    }
    try:
        record = json.loads((Path(session) / "provenance.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return result
    if not isinstance(record, dict):
        return result

    def mapping(value):
        return value if isinstance(value, dict) else {}

    def text(value):
        return str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""

    device = mapping(record.get("capture_device"))
    video, audio = mapping(device.get("video")), mapping(device.get("audio"))
    usb = mapping(video.get("usb"))
    paths = video.get("stable_paths") if isinstance(video.get("stable_paths"), list) else []
    result["hardware"] = HardwareIdentity(
        usb_vendor=text(usb.get("vendor_id")),
        usb_product=text(usb.get("product_id")),
        serial=text(usb.get("serial")),
        driver=text(video.get("driver")),
        card=text(video.get("name")),
        video_path=next((text(path) for path in paths if "by-id" in text(path)), ""),
        audio_device=text(audio.get("device")),
    )
    settings = mapping(record.get("settings"))
    result["video_standard"] = text(settings.get("video_standard") or settings.get("standard")).upper()
    result["video_input"] = text(settings.get("video_input"))
    result["audio_input"] = text(settings.get("audio_input"))
    result["capture_settings"] = {
        key: value
        for key, value in settings.items()
        if key not in ("video_standard", "standard", "video_input", "audio_input")
        and isinstance(value, (str, int, float))
        and not isinstance(value, bool)
    }
    return result
