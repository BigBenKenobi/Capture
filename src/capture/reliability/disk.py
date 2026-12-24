"""Disk-space protection for recordings.

The recorder asks :class:`DiskMonitor` once a second or so. The monitor measures
how fast the master is really growing, works out how long the remaining space
will last, and says when to warn and when to stop. The stop comes while a
safety reserve is still free, so FFmpeg can finalise the master and the app can
write its reports.
"""

import errno
import os
import re
import shutil
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path

# Measured on the USB-Live2: 5.78 GB per 30 minutes of PAL FFV1 + PCM.
MASTER_BYTES_PER_SECOND = 3.2e6
# Noisy tape compresses worse than the PS2 picture that figure came from.
ESTIMATE_MARGIN = 1.25

OK, WARNING, CRITICAL, STOP = "ok", "warning", "critical", "stop"
STORAGE_OK, STORAGE_MISSING, STORAGE_READ_ONLY = "ok", "missing", "read_only"
STORAGE_FILE_LIMIT = "file_limit"  # The drive's format cannot hold a file as large as this recording.

# Formats that cannot hold a file of 4 GB or more (FAT32 and older), as Linux names them.
FILE_LIMITS = {"vfat": 2**32 - 1, "msdos": 2**32 - 1, "fat": 2**32 - 1}
FILE_LIMIT_ADVICE = "Use a drive formatted as exFAT, NTFS or ext4 (or reformat this one, which erases it)."


@dataclass(frozen=True)
class DiskPolicy:
    """Thresholds, all adjustable in settings. Times are minutes of recording left."""

    warning_minutes: float = 30.0
    critical_minutes: float = 10.0
    # Kept free for finalising the master, the reports and the evidence files.
    reserve_bytes: int = 512 * 1024 * 1024
    # Stop when this many seconds of recording would eat into the reserve.
    stop_margin_seconds: float = 20.0
    rate_window_seconds: float = 30.0

    def __post_init__(self):
        if not (
            self.warning_minutes >= self.critical_minutes >= 0
            and self.reserve_bytes >= 0
            and self.stop_margin_seconds >= 0
            and self.rate_window_seconds > 0
        ):
            raise ValueError("Disk thresholds must be non-negative, with warning >= critical.")


DEFAULT_POLICY = DiskPolicy()


@dataclass(frozen=True)
class DiskStatus:
    level: str
    storage: str
    free_bytes: int | None
    usable_bytes: int | None  # free minus the finalisation reserve
    bytes_per_second: float
    seconds_remaining: float | None
    message: str

    def as_dict(self):
        return asdict(self)


def estimate_bytes(seconds, bytes_per_second=MASTER_BYTES_PER_SECOND, margin=ESTIMATE_MARGIN):
    """Space to set aside for a recording of ``seconds``, with headroom for noisy tape."""
    return int(seconds * bytes_per_second * margin)


def storage_state(path):
    """Is the folder there and writable? Distinguishes a missing drive from a read-only one."""
    path = Path(path)
    try:
        flags = os.statvfs(path).f_flag
    except OSError:
        return STORAGE_MISSING
    if flags & os.ST_RDONLY or not os.access(path, os.W_OK | os.X_OK):
        return STORAGE_READ_ONLY
    return STORAGE_OK


def filesystem_type(path, mountinfo="/proc/self/mountinfo"):
    """The format of the drive holding ``path`` as Linux names it (``ext4``, ``vfat``...), or None."""
    try:
        target = Path(path).resolve()
        lines = Path(mountinfo).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    best, kind = -1, None
    for line in lines:
        before, _, after = line.partition(" - ")
        fields, rest = before.split(), after.split()
        if len(fields) < 5 or not rest:
            continue
        mount = Path(fields[4].replace("\\040", " ").replace("\\011", "\t").replace("\\134", "\\"))
        if (mount == target or mount in target.parents) and len(mount.parts) >= best:
            best, kind = len(mount.parts), rest[0]  # A later line for the same place is mounted over the earlier.
    return kind


def file_size_limit(path, mountinfo="/proc/self/mountinfo"):
    """The largest file the drive holding ``path`` can store, or None when there is no small limit."""
    kind = filesystem_type(path, mountinfo)
    if kind == "fuseblk":
        return None  # NTFS or exFAT through FUSE; neither has the 4 GB limit.
    return FILE_LIMITS.get(kind or "")


def _existing(path):
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def preflight(
    folder, seconds=None, policy=DEFAULT_POLICY, usage=shutil.disk_usage, state=storage_state, limit=file_size_limit
):
    """Check before recording starts. ``seconds`` None means "until stopped"."""
    folder = _existing(folder)
    largest = limit(folder)
    if largest and (not seconds or estimate_bytes(seconds) > largest):
        minutes = int(largest / (MASTER_BYTES_PER_SECOND * ESTIMATE_MARGIN) // 60)
        return DiskStatus(
            STOP,
            STORAGE_FILE_LIMIT,
            None,
            None,
            MASTER_BYTES_PER_SECOND,
            None,
            f"This drive is formatted as FAT32, which cannot hold a file larger than 4 GB. A recording reaches "
            f"that after about {minutes} minutes and would be cut off there. {FILE_LIMIT_ADVICE} "
            f"A recording with a stop timer of {minutes} minutes or less can still be made here.",
        )
    storage = state(folder)
    if storage != STORAGE_OK:
        message = (
            "The recording folder is not available. Check that the drive is connected."
            if storage == STORAGE_MISSING
            else "The recording folder is read-only. Choose a folder you can write to."
        )
        return DiskStatus(STOP, storage, None, None, MASTER_BYTES_PER_SECOND, None, message)
    try:
        free = usage(folder).free
    except OSError:
        return DiskStatus(
            STOP,
            STORAGE_MISSING,
            None,
            None,
            MASTER_BYTES_PER_SECOND,
            None,
            "The recording folder is not available. Check that the drive is connected.",
        )
    usable = max(0, free - policy.reserve_bytes)
    room = usable / (MASTER_BYTES_PER_SECOND * ESTIMATE_MARGIN)
    if seconds and estimate_bytes(seconds) > usable:
        return DiskStatus(
            STOP,
            storage,
            free,
            usable,
            MASTER_BYTES_PER_SECOND,
            room,
            f"Not enough space: this recording needs about {estimate_bytes(seconds) / 1e9:.1f} GB "
            f"and {usable / 1e9:.1f} GB is available.",
        )
    if room <= policy.stop_margin_seconds:
        return DiskStatus(
            STOP, storage, free, usable, MASTER_BYTES_PER_SECOND, room, "The disk is too full to start a recording."
        )
    level = CRITICAL if room < policy.critical_minutes * 60 else WARNING if room < policy.warning_minutes * 60 else OK
    message = "" if level == OK else f"Only about {room / 60:.0f} minutes of recording space is free."
    return DiskStatus(level, storage, free, usable, MASTER_BYTES_PER_SECOND, room, message)


class DiskMonitor:
    """Watch free space during one recording.

    ``usage`` and ``state`` can be replaced in tests to inject a full, missing or
    read-only disk.
    """

    def __init__(
        self,
        folder,
        policy=DEFAULT_POLICY,
        usage=shutil.disk_usage,
        state=storage_state,
        initial_rate=MASTER_BYTES_PER_SECOND,
    ):
        self.folder, self.policy = Path(folder), policy
        self._usage, self._state = usage, state
        self._samples = deque()
        self._rate = float(initial_rate)
        self.level = OK
        self.last = None

    def _measure_rate(self, now, master_bytes):
        if master_bytes is None:
            return
        self._samples.append((now, master_bytes))
        while len(self._samples) > 2 and now - self._samples[1][0] >= self.policy.rate_window_seconds:
            self._samples.popleft()
        (start, first), (end, last) = self._samples[0], self._samples[-1]
        # Trust the measurement once it covers a few seconds; never assume slower than
        # half the expected rate, so a quiet start cannot hide an approaching limit.
        if end - start >= 5 and last > first:
            self._rate = max((last - first) / (end - start), MASTER_BYTES_PER_SECOND / 2)

    def sample(self, now, master_bytes=None):
        """Return the current :class:`DiskStatus`. ``level == "stop"`` means stop recording now."""
        self._measure_rate(now, master_bytes)
        policy = self.policy
        storage = self._state(self.folder)
        free = None
        if storage != STORAGE_MISSING:
            try:
                free = self._usage(self.folder).free
            except OSError:
                storage = STORAGE_MISSING
        if storage == STORAGE_MISSING:
            status = DiskStatus(
                STOP,
                storage,
                None,
                None,
                self._rate,
                None,
                "The recording drive has disappeared. Recording cannot continue; whatever was already written is kept.",
            )
        elif storage == STORAGE_READ_ONLY:
            status = DiskStatus(
                STOP,
                storage,
                free,
                None,
                self._rate,
                None,
                "The recording drive has become read-only. Recording cannot continue; "
                "whatever was already written is kept.",
            )
        else:
            usable = max(0, free - policy.reserve_bytes)
            remaining = usable / self._rate
            if remaining <= policy.stop_margin_seconds:
                level, message = (
                    STOP,
                    ("The disk is almost full. Recording is being stopped now so the master can be finished safely."),
                )
            elif remaining < policy.critical_minutes * 60:
                level, message = (
                    CRITICAL,
                    (
                        f"About {max(1, round(remaining / 60))} minutes of disk space left. "
                        "Recording will stop by itself before the disk fills."
                    ),
                )
            elif remaining < policy.warning_minutes * 60:
                level, message = WARNING, f"About {round(remaining / 60)} minutes of disk space left."
            else:
                level, message = OK, ""
            status = DiskStatus(level, storage, free, usable, self._rate, remaining, message)
        self.level, self.last = status.level, status
        return status


_WRITE_ERRORS = (
    ("disk_full", errno.ENOSPC, r"No space left on device"),
    ("disk_full", errno.EDQUOT, r"Disk quota exceeded"),
    ("disk_full", errno.EFBIG, r"File too large"),
    ("read_only", errno.EROFS, r"Read-only file system"),
    ("storage_disconnected", errno.EIO, r"Input/output error"),
    ("storage_disconnected", errno.ENODEV, None),
    ("storage_disconnected", errno.ENOENT, None),
    ("storage_disconnected", errno.ESTALE, r"Stale file handle"),
    ("storage_disconnected", errno.ENOTCONN, r"Transport endpoint is not connected"),
)
_EXPLANATIONS = {
    "disk_full": "The disk filled up while recording.",
    "read_only": "The recording drive became read-only while recording.",
    "storage_disconnected": "The recording drive stopped responding or was disconnected.",
}


def classify_write_error(error):
    """Name the storage failure behind an ``OSError`` or a line of FFmpeg's log.

    Returns ``(kind, plain explanation)`` or ``None`` when it is not a storage failure.
    Log lines are only matched when they concern writing an output file.
    """
    if isinstance(error, OSError):
        for kind, number, _ in _WRITE_ERRORS:
            if error.errno == number:
                return kind, _EXPLANATIONS[kind]
        return None
    for line in str(error).splitlines():
        if not re.search(
            r"\bwrit|(?<!de)mux|av_interleaved_write_frame|Error (opening|closing) (output )?file|"
            r"Could not open file",
            line,
            re.I,
        ):
            continue
        for kind, _, pattern in _WRITE_ERRORS:
            if pattern and re.search(pattern, line):
                return kind, _EXPLANATIONS[kind]
    return None


def new_session_folder(root, name):
    """Create a new, empty session folder. An existing folder is never reused.

    ``Tape 12`` becomes ``Tape 12 (2)``, ``Tape 12 (3)``… if the name is taken.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for number in range(1, 10000):
        folder = root / (name if number == 1 else f"{name} ({number})")
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            continue
    raise FileExistsError(f"No free folder name for {name!r} in {root}.")


def refuse_overwrite(path):
    """Raise if ``path`` exists. Call before any tool is pointed at an output file."""
    if os.path.lexists(path):
        raise FileExistsError(f"{path} already exists and will not be overwritten.")
    return Path(path)
