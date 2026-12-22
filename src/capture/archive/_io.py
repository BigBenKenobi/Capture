"""Low-level file helpers shared by the archive modules."""

from datetime import datetime, timezone
import hashlib
from importlib import metadata
import os
from pathlib import Path

CHUNK = 4 * 1024 * 1024


class Cancelled(Exception):
    """The caller asked a long-running archive operation to stop."""


class FileChanged(OSError):
    """A file changed while it was being read, so its checksum would be meaningless."""


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def application_version():
    try:
        return metadata.version("capture")
    except metadata.PackageNotFoundError:
        return None


def fsync_directory(path):
    """Make a rename or new file in ``path`` durable; some filesystems cannot, which is fine."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def atomic_write_bytes(path, data):
    """Replace ``path`` in one step, so a crash leaves either the old or the new content."""
    path = Path(path)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    fsync_directory(path.parent)


def _drop_cache(descriptor):
    """Ask the kernel to forget cached pages so the next read comes from the storage itself."""
    try:
        os.posix_fadvise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
    except (AttributeError, OSError):
        pass


def hash_file(path, on_bytes=None, cancelled=None, from_storage=False, sink=None):
    """Return ``(sha256 hex, size)`` for ``path``, read in bounded chunks.

    ``on_bytes(count)`` reports progress and ``cancelled()`` may stop the read.
    ``from_storage`` drops the page cache first, so a freshly written copy is
    read back from the device and not from memory. ``sink`` receives every
    chunk, which lets a copy be hashed with a single read of the source.
    Raises :class:`FileChanged` if the file is modified during the read.
    """
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb", buffering=0) as handle:
        before = os.fstat(handle.fileno())
        if from_storage:
            _drop_cache(handle.fileno())
        while True:
            if cancelled is not None and cancelled():
                raise Cancelled(str(path))
            chunk = handle.read(CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
            if sink is not None:
                sink(chunk)
            if on_bytes is not None:
                on_bytes(len(chunk))
        after = os.fstat(handle.fileno())
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or size != after.st_size:
        raise FileChanged(f"{path} changed while it was being read")
    return digest.hexdigest(), size
