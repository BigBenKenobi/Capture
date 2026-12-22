"""Crash-safe reads and writes for small metadata files.

A metadata file is either the complete old version or the complete new version, never a
half-written one: the new content goes to a temporary file in the same folder, is flushed
to disk, and then replaces the target in one rename.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

_MISSING: Any = object()


def _fsync_directory(directory: Path) -> None:
    # Make the rename itself durable. Some filesystems do not support this; that is not an error.
    with contextlib.suppress(OSError):
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def write_bytes_atomic(path: str | os.PathLike[str], data: bytes) -> None:
    """Replace ``path`` with ``data`` atomically and durably."""
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            # Keep the permissions of the file being replaced; mkstemp creates 0600.
            with contextlib.suppress(OSError):
                os.chmod(temporary, path.stat().st_mode & 0o777)
        else:
            umask = os.umask(0)
            os.umask(umask)
            with contextlib.suppress(OSError):
                os.chmod(temporary, 0o666 & ~umask)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    _fsync_directory(path.parent)


def write_text_atomic(path: str | os.PathLike[str], text: str) -> None:
    write_bytes_atomic(path, text.encode("utf-8"))


def write_json_atomic(path: str | os.PathLike[str], value: Any, *, indent: int | None = 2) -> None:
    """Write ``value`` as JSON. Values JSON cannot represent (paths, enums) are written as text."""
    write_text_atomic(path, json.dumps(value, indent=indent, default=str, ensure_ascii=False) + "\n")


def read_json(path: str | os.PathLike[str], default: Any = None) -> Any:
    """Read a JSON file, returning ``default`` when it is missing, unreadable or damaged.

    Never raises for bad content, so one damaged file cannot stop the library from loading.
    Use :func:`read_json_checked` when the caller needs to know why a file could not be read.
    """
    value, _ = read_json_checked(path, default)
    return value


def read_json_checked(path: str | os.PathLike[str], default: Any = None) -> tuple[Any, str | None]:
    """Like :func:`read_json`, and also return a plain-language problem (``None`` when fine)."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default, f"{path.name} is missing"
    except (OSError, UnicodeDecodeError) as error:
        return default, f"{path.name} cannot be read ({error})"
    if not text.strip():
        return default, f"{path.name} is empty"
    try:
        return json.loads(text), None
    except ValueError as error:
        return default, f"{path.name} is damaged ({error})"
