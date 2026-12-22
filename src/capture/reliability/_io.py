"""Small file helpers shared by the reliability and recovery modules."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json_atomic(path, value):
    """Replace ``path`` with ``value`` so a crash leaves the old or the new file, never half."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("w") as handle:
            handle.write(json.dumps(value, indent=2, default=str) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    try:  # Make the rename itself durable; not every filesystem allows this.
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError:
        pass


def read_json(path):
    """Return ``(value, problem)``. Missing or damaged files never raise."""
    path = Path(path)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None, "missing"
    except OSError as error:
        return None, f"unreadable: {error}"
    except UnicodeDecodeError as error:
        return None, f"damaged: {error}"
    try:
        return json.loads(text), None
    except ValueError as error:
        return None, f"damaged: {error}"
