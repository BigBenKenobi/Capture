"""Restoration presets: named, reusable picture and sound settings.

Built-in presets are starting points, not verified tape corrections: tuning
against real VHS footage is still pending.  Presets the person saves are kept
as one small JSON file each and are written atomically.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from capture.restoration.audio import AudioRestoration, Hum, NoiseReduction
from capture.restoration.serialise import SettingsError, from_plain, to_plain
from capture.restoration.video import Denoise, Edges, Sharpen, VideoRestoration

KIND = "restoration-preset"
VERSION = 1


@dataclass(frozen=True)
class RestorationPreset:
    name: str = ""
    description: str = ""
    video: VideoRestoration = field(default_factory=VideoRestoration)
    audio: AudioRestoration = field(default_factory=AudioRestoration)
    built_in: bool = False

    def to_dict(self) -> dict:
        data = to_plain(self)
        data.pop("built_in")
        return {"kind": KIND, "schema_version": VERSION, **data}


BUILT_IN = {
    preset.name: preset
    for preset in (
        RestorationPreset("Neutral", "No restoration: the picture and sound as captured.", built_in=True),
        RestorationPreset(
            "VHS light clean",
            "Hides head-switching noise and gently reduces colour noise and hiss.",
            VideoRestoration(mask=Edges(bottom=8), denoise=Denoise(1.5, 3.0, 2.0, 4.0)),
            AudioRestoration(hum=Hum(highpass_hz=30.0), noise=NoiseReduction(reduction_db=6.0)),
            built_in=True,
        ),
        RestorationPreset(
            "VHS strong clean",
            "For noisy tapes: stronger noise reduction, hum removal and a little sharpening.",
            VideoRestoration(mask=Edges(bottom=10), denoise=Denoise(3.0, 6.0, 4.0, 8.0), sharpen=Sharpen(amount=0.3)),
            AudioRestoration(hum=Hum(enabled=True, highpass_hz=40.0), noise=NoiseReduction(reduction_db=12.0)),
            built_in=True,
        ),
    )
}


def _file_name(name: str) -> str:
    slug = re.sub(r"[^\w\- ]+", "", name).strip().replace(" ", "-").lower()
    if not slug:
        raise ValueError("A preset needs a name made of letters or numbers.")
    return slug[:80] + ".json"


class PresetStore:
    """Built-in presets plus the person's own, stored in ``folder``."""

    def __init__(self, folder: Path | str):
        self.folder = Path(folder)
        self.warnings: list[str] = []

    def _saved(self) -> dict[str, RestorationPreset]:
        presets: dict[str, RestorationPreset] = {}
        self.warnings = []
        if not self.folder.is_dir():
            return presets
        for path in sorted(self.folder.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or data.get("kind") != KIND:
                    raise SettingsError("not a restoration preset")
                version = data.get("schema_version", VERSION)
                if not isinstance(version, int) or version > VERSION:
                    raise SettingsError("saved by a newer version of Capture")
                preset = from_plain(RestorationPreset, data, "preset")
                if not preset.name:
                    raise SettingsError("the preset has no name")
                if preset.video.problems() or preset.audio.problems():
                    raise SettingsError("the preset holds out-of-range values")
            except (OSError, ValueError) as error:
                self.warnings.append(f"The preset file {path.name} was skipped: {error}")
                continue
            presets[preset.name] = preset
        return presets

    def all(self) -> dict[str, RestorationPreset]:
        """Every preset by name; built-in names cannot be replaced."""
        return {**self._saved(), **BUILT_IN}

    def get(self, name: str) -> RestorationPreset:
        presets = self.all()
        if name not in presets:
            raise KeyError(f"There is no restoration preset called {name!r}.")
        return presets[name]

    def save(self, name: str, video: VideoRestoration, audio: AudioRestoration, description: str = "") -> Path:
        from capture.conversion.jobqueue import write_json_atomic

        name = name.strip()
        if name in BUILT_IN:
            raise ValueError(f"{name!r} is a built-in preset; save under another name.")
        issues = video.problems() + audio.problems()
        if issues:
            raise ValueError(" ".join(issues))
        path = self.folder / _file_name(name)
        write_json_atomic(path, RestorationPreset(name, description, video, audio).to_dict())
        return path

    def delete(self, name: str) -> None:
        if name in BUILT_IN:
            raise ValueError("Built-in presets cannot be deleted.")
        path = self.folder / _file_name(name)
        if not path.exists():
            raise KeyError(f"There is no saved preset called {name!r}.")
        path.unlink()
