"""Versions of Capture and everything it depends on, for logs and diagnostic reports."""

from __future__ import annotations

import platform
import shutil
import subprocess
import sys
from typing import Any

from .. import __version__

TOOLS: dict[str, list[str]] = {
    "ffmpeg": ["-hide_banner", "-version"],
    "ffprobe": ["-hide_banner", "-version"],
    "v4l2-ctl": ["--version"],
    "arecord": ["--version"],
    "stdbuf": ["--version"],
}


def _tool(name: str, arguments: list[str]) -> dict[str, Any]:
    path = shutil.which(name)
    if not path:
        return {"found": False}
    try:
        result = subprocess.run([path, *arguments], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        return {"found": True, "path": path, "error": str(error)}
    lines = (result.stdout or result.stderr).strip().splitlines()
    info: dict[str, Any] = {"found": True, "path": path, "version": lines[0] if lines else ""}
    configuration = next((line for line in lines if line.startswith("configuration:")), None)
    if configuration:
        info["configuration"] = configuration.removeprefix("configuration:").strip()
    return info


def _os_release() -> dict[str, str]:
    try:
        return platform.freedesktop_os_release()
    except OSError:
        return {}


def _qt() -> dict[str, Any]:
    try:
        import PySide6
        from PySide6.QtCore import qVersion
    except ImportError as error:
        return {"found": False, "error": str(error)}
    return {"found": True, "pyside6": PySide6.__version__, "qt": qVersion()}


def collect_versions() -> dict[str, Any]:
    """Everything needed to reproduce or investigate a problem. Never raises."""
    release = _os_release()
    return {
        "capture": __version__,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "os": release.get("PRETTY_NAME", ""),
        "kernel": platform.release(),
        "machine": platform.machine(),
        "qt": _qt(),
        "tools": {name: _tool(name, arguments) for name, arguments in TOOLS.items()},
    }


def describe_versions(versions: dict[str, Any] | None = None) -> str:
    """The same information as plain text, one item per line."""
    versions = versions or collect_versions()
    lines = [
        f"Capture {versions['capture']}",
        f"Python {versions['python']} on {versions['os'] or versions['platform']} (kernel {versions['kernel']})",
    ]
    qt = versions["qt"]
    lines.append(f"PySide6 {qt['pyside6']} / Qt {qt['qt']}" if qt.get("found") else "PySide6: not installed")
    for name, info in versions["tools"].items():
        if not info.get("found"):
            lines.append(f"{name}: NOT FOUND")
        else:
            lines.append(f"{name}: {info.get('version') or info.get('error', 'unknown')}")
    return "\n".join(lines)
