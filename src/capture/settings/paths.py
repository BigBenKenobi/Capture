"""Where Capture keeps recordings and its own files."""

import os
from pathlib import Path


def source_checkout():
    """The repository root when running from a source checkout, else None."""
    root = Path(__file__).resolve().parents[3]
    return root if (root / "pyproject.toml").is_file() and (root / "src" / "capture").is_dir() else None


def default_capture_root():
    """Default folder for new recordings.

    A source checkout keeps using ``<checkout>/captures`` so sessions recorded before the
    application was packaged stay visible. An installed copy uses ``~/Videos/Capture``.
    """
    checkout = source_checkout()
    if checkout is not None:
        return checkout / "captures"
    return Path.home() / "Videos" / "Capture"


def state_dir():
    """Per-user folder for logs and other application state (XDG state directory)."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "capture"


def config_dir():
    """Per-user folder for settings (XDG configuration directory).

    ``CAPTURE_CONFIG_DIR`` overrides it, which the tests use.
    """
    override = os.environ.get("CAPTURE_CONFIG_DIR")
    if override:
        return Path(override)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "capture"
