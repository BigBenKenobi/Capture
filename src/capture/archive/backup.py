"""Copy a session to backup storage and independently verify the copy.

Guarantees:

* The source is only ever read.
* A source file that no longer matches its manifest is never copied over
  anything; the backup stops and reports it.
* Every file is written under a temporary name, flushed to storage, read back
  from the storage and compared before it takes its final name.
* An existing backup file is never overwritten by a failed or unverified copy.
  A backup file found damaged is kept (renamed aside) even when repaired.
* Free space is checked before anything is written.
"""

import errno
import os
import shutil
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from ..reliability.disk import FILE_LIMIT_ADVICE, file_size_limit
from . import history
from ._io import Cancelled, FileChanged, fsync_directory, hash_file, utc_now
from .manifest import MANIFEST_NAME, ManifestError, ManifestMissing, read_manifest, role_of
from .verify import MISSING, MODIFIED, OK, FileResult, VerifyResult, check_file, event_for, verify_files

PARTIAL_SUFFIX = ".capture-partial"
RESERVE_BYTES = 64 * 1024 * 1024  # Left free on the backup storage for its own bookkeeping.
REPRODUCIBLE_DIRECTORIES = ("derivatives", "previews")  # Can be regenerated from the master.
_HISTORY = history.HISTORY_PATH.as_posix()


class BackupError(Exception):
    """The backup could not be completed; existing backup files were left as they were."""


class InsufficientSpace(BackupError):
    def __init__(self, destination, required, available):
        self.destination, self.required, self.available = Path(destination), required, available
        super().__init__(f"Not enough space on {destination}: {required:,} bytes needed, {available:,} available")


class BackupConflict(BackupError):
    """The destination already holds a different recording under this session's name."""


class SourceIntegrityError(BackupError):
    """A source file no longer matches its manifest, so it was not copied."""

    def __init__(self, problems):
        self.problems = problems
        super().__init__(
            "Source does not match its checksum manifest: "
            + "; ".join(f"{item.path} is {item.status}" for item in problems)
        )


@dataclass
class BackupResult:
    source: str
    destination: str
    started_at: str
    finished_at: str | None = None
    copied: list = field(default_factory=list)
    already_present: list = field(default_factory=list)
    repaired: list = field(default_factory=list)
    bytes_copied: int = 0
    verification: VerifyResult | None = None
    history_recorded: bool = False

    @property
    def passed(self):
        return self.verification is not None and self.verification.passed

    @property
    def result(self):
        return "passed" if self.passed else "failed"


@dataclass
class BackupPlan:
    source: Path
    destination: Path
    manifest: dict
    files: list  # Relative POSIX paths: checksummed files first, then the rest.
    bytes_to_copy: int
    bytes_free: int
    reserve: int

    @property
    def bytes_required(self):
        return self.bytes_to_copy + self.reserve if self.bytes_to_copy else 0

    @property
    def fits(self):
        return self.bytes_required <= self.bytes_free


def _session_files(source, include_reproducible):
    files = []
    for directory, names, filenames in os.walk(source):
        relative = Path(directory).relative_to(source)
        if relative == Path(".") and not include_reproducible:
            names[:] = [name for name in names if name not in REPRODUCIBLE_DIRECTORIES]
        for name in sorted(filenames):
            path = Path(directory) / name
            if name.endswith((".tmp", PARTIAL_SUFFIX)) or ".damaged-" in name or path.is_symlink():
                continue
            files.append((relative / name).as_posix())
    return sorted(files)


def _too_large(name, size):
    return (
        f"{name} is {size / 1e9:.1f} GB, and the backup drive is formatted as FAT32, which cannot hold a file "
        f"larger than 4 GB. Nothing was copied. {FILE_LIMIT_ADVICE}"
    )


def plan_backup(session, backup_root, include_reproducible=False, reserve=RESERVE_BYTES):
    """Work out what a backup would copy and whether it fits, without writing anything."""
    source, root = Path(session).resolve(), Path(backup_root)
    manifest = read_manifest(source)
    # A missing root is usually an unplugged or unmounted drive. Creating it would
    # quietly "back up" onto the same disk as the original.
    if not root.is_dir():
        raise BackupError(f"Backup location {root} is not available; is the drive connected and mounted?")
    root = root.resolve()
    destination = root / source.name
    if destination == source or source in destination.parents or destination in source.parents:
        raise BackupError("The backup location must be separate from the session folder")
    if destination.exists() and not destination.is_dir():
        raise BackupConflict(f"{destination} exists and is not a folder")
    try:
        previous = read_manifest(destination)
    except ManifestMissing:
        previous = {}
    except ManifestError as error:
        raise BackupConflict(f"The manifest already in {destination} is damaged: {error}") from None
    different = sorted(name for name, digest in previous.items() if manifest.get(name) != digest)
    if different:
        raise BackupConflict(
            f"{destination} already holds a different recording (checksums differ for {', '.join(different)})"
        )
    present = _session_files(source, include_reproducible)
    listed = sorted(manifest, key=lambda name: (role_of(name) != "master", name))
    others = [name for name in present if name not in manifest and name not in (MANIFEST_NAME, _HISTORY)]
    to_copy = 0
    largest = file_size_limit(root)
    for name in listed + others:
        try:
            size = (source / name).stat().st_size
        except OSError:
            continue  # Reported as missing when the copy reaches it.
        if largest and size > largest:
            raise BackupError(_too_large(name, size))
        target = destination / name
        if not target.is_file() or target.stat().st_size != size:
            to_copy += size
    return BackupPlan(source, destination, manifest, listed + others, to_copy, shutil.disk_usage(root).free, reserve)


def _copy_verified(source, target, expected, on_bytes, cancelled, name=None):
    """Copy to a temporary name, read it back from storage, then rename into place.

    Returns ``(source hash, bytes)``. ``expected`` is the manifest hash, or
    ``None`` for files outside the manifest (their source read is the reference).
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f".{target.name}{PARTIAL_SUFFIX}")
    try:
        with partial.open("wb") as handle:
            digest, size = hash_file(source, on_bytes, cancelled, sink=handle.write)
            if expected is not None and digest != expected:
                raise SourceIntegrityError(
                    [FileResult(name or source.name, role_of(name or source.name), MODIFIED, expected, digest, size)]
                )
            handle.flush()
            os.fsync(handle.fileno())
        try:
            shutil.copystat(source, partial)
        except OSError:
            pass  # Some backup filesystems cannot hold the original's times or permissions.
        written, _ = hash_file(partial, cancelled=cancelled, from_storage=True)
        if written != digest:
            raise BackupError(
                f"The copy of {source.name} read back from the backup storage does not "
                f"match the original; the storage or connection may be faulty"
            )
        os.replace(partial, target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    fsync_directory(target.parent)
    return digest, size


def _set_aside(path):
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    aside = path.with_name(f"{path.name}.damaged-{stamp}")
    counter = 1
    while aside.exists():
        counter += 1
        aside = path.with_name(f"{path.name}.damaged-{stamp}-{counter}")
    path.rename(aside)
    return aside


def backup_session(
    session,
    backup_root,
    *,
    repair=False,
    include_reproducible=False,
    reserve=RESERVE_BYTES,
    on_bytes=None,
    cancelled=None,
    record=True,
):
    """Back up ``session`` into ``backup_root/<session name>`` and verify the copy.

    Safe to run again: files already present and intact are checked, not
    recopied, so an interrupted backup resumes. ``repair`` replaces backup
    files that fail their checksum, keeping the damaged file beside the new one.

    Raises :class:`BackupError` (or a subclass) when the backup cannot be made,
    and ``ManifestMissing`` when the session has no checksums yet. A returned
    result with ``passed`` false means the copy exists but did not fully verify.
    """
    source = Path(session).resolve()
    started = utc_now()

    def fail(error, reason):
        if record:
            history.try_append(
                source,
                {
                    "kind": "backup",
                    "at": utc_now(),
                    "started_at": started,
                    "location": str(source),
                    "destination": str(Path(backup_root) / source.name),
                    "result": "incomplete",
                    "reason": reason,
                    "summary": str(error),
                },
            )

    try:
        plan = plan_backup(source, backup_root, include_reproducible, reserve)
        if not plan.fits:
            raise InsufficientSpace(plan.destination, plan.bytes_required, plan.bytes_free)
    except InsufficientSpace as error:
        fail(error, "insufficient-space")
        raise
    except BackupConflict as error:
        fail(error, "conflict")
        raise
    except BackupError as error:
        fail(error, "destination-unavailable")
        raise

    destination, manifest = plan.destination, plan.manifest
    result = BackupResult(str(source), str(destination), started)
    checks = VerifyResult(str(destination), started)
    try:
        destination.mkdir(exist_ok=True)
        for name in plan.files:
            origin, target, expected = source / name, destination / name, manifest.get(name)
            if expected is None:
                _copy_unlisted(origin, target, result, name, on_bytes, cancelled)
                continue
            if not origin.is_file():
                raise SourceIntegrityError([FileResult(name, role_of(name), MISSING, expected)])
            if target.exists():
                item = check_file(destination, name, expected, on_bytes, cancelled, from_storage=True)
                if item.status == OK:
                    result.already_present.append(name)
                    checks.files.append(item)
                    continue
                if not repair:
                    item.detail = "The backup copy is damaged and was left in place; run a repair backup."
                    checks.files.append(item)
                    continue
            # A corrupt source must never displace a backup copy, so the source is
            # checked against the manifest as part of this single read.
            _, size = _copy_verified_with_repair(origin, target, expected, result, name, on_bytes, cancelled)
            result.copied.append(name)
            result.bytes_copied += size
            checks.files.append(FileResult(name, role_of(name), OK, expected, expected, size))
        _copy_verified(source / MANIFEST_NAME, destination / MANIFEST_NAME, None, None, cancelled)
    except Cancelled as error:
        fail(error, "cancelled")
        raise
    except SourceIntegrityError as error:
        if record:
            history.try_append(
                source,
                {
                    "kind": "verify",
                    "at": utc_now(),
                    "started_at": started,
                    "location": str(source),
                    "result": "failed",
                    "summary": str(error),
                    "found_during": "backup",
                    "files": [vars(item) for item in error.problems],
                },
            )
        fail(error, "source-integrity")
        raise
    except FileChanged as error:
        fail(error, "source-changing")
        raise BackupError(str(error)) from error
    except OSError as error:
        if error.errno in (errno.ENOSPC, errno.EDQUOT):
            wrapped = InsufficientSpace(destination, plan.bytes_required, shutil.disk_usage(destination).free)
            fail(wrapped, "insufficient-space")
            raise wrapped from error
        if error.errno == errno.EFBIG:
            wrapped = BackupError(
                "The backup drive cannot hold a file this large (FAT32 stops at 4 GB). The unfinished copy was "
                f"removed and the earlier backup, if any, is unchanged. {FILE_LIMIT_ADVICE}"
            )
            fail(wrapped, "file-too-large")
            raise wrapped from error
        fail(error, "storage-error")
        raise BackupError(f"Backup storage failed: {error}") from error

    checks.finished_at = result.finished_at = utc_now()
    result.verification = checks
    if record:
        stored = history.try_append(
            source,
            event_for(
                checks,
                kind="backup",
                location=str(source),
                destination=str(destination),
                copied=result.copied,
                already_present=result.already_present,
                repaired=result.repaired,
                bytes_copied=result.bytes_copied,
            ),
        )
        result.history_recorded = stored is not None
        _share_history(source, destination)
    return result


def _copy_verified_with_repair(origin, target, expected, result, name, on_bytes, cancelled):
    if not target.exists():
        return _copy_verified(origin, target, expected, on_bytes, cancelled, name)
    # Verify the replacement under its own name before the damaged file moves.
    staged = target.with_name(f"{target.name}.replacement")
    try:
        copied = _copy_verified(origin, staged, expected, on_bytes, cancelled, name)
        aside = _set_aside(target)
        os.replace(staged, target)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    fsync_directory(target.parent)
    result.repaired.append({"path": name, "damaged_copy_kept_as": aside.name})
    return copied


def _copy_unlisted(origin, target, result, name, on_bytes, cancelled):
    """Working files (notes, reports, edits): the backup follows the current source."""
    if not origin.is_file():
        return  # Removed since planning; nothing to protect.
    if target.is_file() and target.stat().st_size == origin.stat().st_size:
        if hash_file(target, cancelled=cancelled)[0] == hash_file(origin, cancelled=cancelled)[0]:
            result.already_present.append(name)
            return
    _, size = _copy_verified(origin, target, None, on_bytes, cancelled)
    result.copied.append(name)
    result.bytes_copied += size


def _share_history(source, destination):
    """Keep both histories complete: each learns the other's events."""
    for target, origin in ((source, destination), (destination, source)):
        try:
            history.merge_into(target, origin)
        except OSError:
            pass


def refresh_working_file(session, backup_root, name="session.json"):
    """Re-copy one working file after it changed because of the backup itself.

    The session's stored archive state is updated only once a backup has been verified,
    which is after ``session.json`` was copied; this brings the copy up to date.
    """
    source = Path(session).resolve()
    destination = Path(backup_root).resolve() / source.name
    if (source / name).is_file() and destination.is_dir() and name not in read_manifest(source):
        _copy_unlisted(
            source / name, destination / name, BackupResult(str(source), str(destination), utc_now()), name, None, None
        )


def verify_backup(session, backup_root, record=True, on_bytes=None, cancelled=None):
    """Re-check an existing backup against the *source* session's manifest.

    This is the periodic check for backup storage. It reads only the backup
    files and does not trust the manifest stored with them.
    """
    source = Path(session).resolve()
    destination = Path(backup_root).resolve() / source.name
    manifest = read_manifest(source)
    if not destination.is_dir():
        raise BackupError(f"No backup of {source.name} at {destination}; is the drive connected and mounted?")
    result = verify_files(destination, manifest, on_bytes, cancelled, from_storage=True)
    if record:
        stored = history.try_append(
            source, event_for(result, kind="backup-verify", location=str(source), destination=str(destination))
        )
        result.history_recorded = stored is not None
        _share_history(source, destination)
    return result


def archive_state(session):
    """The session's archive state from its history.

    ``local_only``: no backup has been attempted.
    ``backup_pending``: a backup was attempted but none has completed.
    ``verified``: the latest check of a backup copy passed.
    ``verification_failed``: the latest check of a backup copy found a problem.

    Every backup made here is verified as it is written, so the plan's
    ``backed_up`` (copied, not yet verified) state is never reported.
    """
    relevant = [event for event in history.events(session) if event.get("kind") in ("backup", "backup-verify")]
    if not relevant:
        return "local_only"
    completed = [event for event in relevant if event.get("result") in ("passed", "failed")]
    if not completed:
        return "backup_pending"
    return "verified" if completed[-1]["result"] == "passed" else "verification_failed"


__all__ = [
    "BackupConflict",
    "BackupError",
    "BackupPlan",
    "BackupResult",
    "InsufficientSpace",
    "SourceIntegrityError",
    "archive_state",
    "backup_session",
    "plan_backup",
    "refresh_working_file",
    "verify_backup",
]
