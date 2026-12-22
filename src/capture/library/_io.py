"""Small file helpers shared by the tape-management modules.

Everything here is standard library only.  Metadata is always written to a
temporary file in the same folder, flushed to disk and then renamed over the
destination, so a crash or power cut leaves either the old file or the new
one, never half of each.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


def atomic_write_text(path: Path | str, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    try:
        directory = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(directory)
    except OSError:
        pass
    finally:
        os.close(directory)


def atomic_write_json(path: Path | str, value: Any) -> None:
    atomic_write_text(path, json.dumps(value, indent=2, ensure_ascii=False, sort_keys=False) + "\n")


def read_json(path: Path | str, default: Any = None) -> Any:
    """Read JSON, returning ``default`` when the file is missing or damaged.

    Library code must keep working when one session has broken metadata, so
    callers that want to tell "missing" from "damaged" use ``read_json_checked``.
    """
    return read_json_checked(path, default)[0]


def read_json_checked(path: Path | str, default: Any = None) -> tuple[Any, str | None]:
    """Return ``(value, problem)``; ``problem`` is None, "missing" or a damage description."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return default, "missing"
    except (OSError, UnicodeDecodeError) as error:
        return default, f"unreadable: {error}"
    try:
        return json.loads(text), None
    except ValueError as error:
        return default, f"damaged: {error}"
