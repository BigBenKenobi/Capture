"""Library actions that change things on disk: rename, duplicates, removal.

Rules these follow:

* The contents of a master are never opened for writing.
* "Remove from library" only *moves* a session folder into the library's
  ``.capture-trash`` folder (a rename on the same filesystem).  It can be undone.
* Permanent deletion is a separate call that only accepts an entry already in
  the trash and needs the exact folder name typed back.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from capture.library._io import atomic_write_json, read_json, read_json_checked
from capture.library.index import SessionRecord, build_record
from capture.library.layout import MASTER, SessionPaths
from capture.metadata.tape import load_tape, save_tape

TRASH_NAME = ".capture-trash"
REMOVAL_NOTE = "removal.json"
BACKED_UP_STATES = ("backed_up", "verified")
_FINGERPRINT_CHUNK = 1024 * 1024
_FORBIDDEN = set("/\\\0")


class LibraryActionError(Exception):
    """An action was refused; the message is written for the person using the app."""


# -------------------------------------------------------------------- rename
def _check_folder_name(name: str) -> str:
    name = name.strip()
    if not name or name in (".", "..") or name.startswith(".") or _FORBIDDEN & set(name):
        raise LibraryActionError(f"'{name}' cannot be used as a folder name.")
    return name


def rename_tape(session_root: Path | str, new_label: str, rename_folder: bool = False) -> Path:
    """Change a tape's label; optionally rename its folder to match.  Returns the session folder.

    By default only tape.json changes.  A folder rename refuses to replace
    anything that already exists and moves the folder as a whole, so no file
    inside it is rewritten.
    """
    root = Path(session_root)
    label = new_label.strip()
    if not label:
        raise LibraryActionError("The new name is empty.")
    if not root.is_dir():
        raise LibraryActionError(f"The recording folder {root} does not exist.")
    target = root
    if rename_folder:
        target = root.with_name(_check_folder_name(label))
        if target != root and (target.exists() or target.is_symlink()):
            raise LibraryActionError(f"A folder called '{target.name}' already exists. Nothing was renamed.")
    meta = load_tape(root)
    meta.label = label
    save_tape(root, meta)
    if target != root:
        os.rename(root, target)
    return target


# ---------------------------------------------------------------- duplicates
def quick_fingerprint(master: Path | str) -> str | None:
    """sha256 over the file size plus the first and last 1 MiB.  Fast, read-only, not a full checksum."""
    master = Path(master)
    try:
        size = master.stat().st_size
        digest = hashlib.sha256(str(size).encode())
        with master.open("rb") as stream:
            digest.update(stream.read(_FINGERPRINT_CHUNK))
            if size > _FINGERPRINT_CHUNK:
                stream.seek(max(_FINGERPRINT_CHUNK, size - _FINGERPRINT_CHUNK))
                digest.update(stream.read(_FINGERPRINT_CHUNK))
    except OSError:
        return None
    return digest.hexdigest()


def manifest_master_checksum(session_root: Path | str) -> str | None:
    """The master's sha256 from manifest.sha256 (``<hex>  master.mkv`` lines), if recorded."""
    try:
        lines = SessionPaths(session_root).manifest.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[1].lstrip("*").strip() in (MASTER, f"./{MASTER}") and len(parts[0]) == 64:
            return parts[0].lower()
    return None


@dataclass(frozen=True)
class DuplicateGroup:
    reason: str  # "tape_id", "checksum" or "content"
    key: str
    folders: tuple[str, ...]  # session folder paths


def find_duplicates(records: Iterable[SessionRecord]) -> list[DuplicateGroup]:
    """Sessions that look like the same recording.

    Reported when two folders share a tape ID *and* part number, share a
    manifest checksum for the master, or have masters of identical size whose
    quick fingerprints match.  Nothing is changed; the caller decides.
    """
    records = [record for record in records if not record.missing]
    groups: list[DuplicateGroup] = []
    seen: set[frozenset[str]] = set()

    def add(reason: str, buckets: dict[str, list[SessionRecord]]) -> None:
        for key, members in sorted(buckets.items()):
            folders = tuple(sorted({member.path for member in members}))
            if len(folders) > 1 and frozenset(folders) not in seen:
                seen.add(frozenset(folders))
                groups.append(DuplicateGroup(reason, key, folders))

    by_id: dict[str, list[SessionRecord]] = {}
    by_checksum: dict[str, list[SessionRecord]] = {}
    by_size: dict[int, list[SessionRecord]] = {}
    for record in records:
        if record.tape_id:
            by_id.setdefault(f"{record.tape_id} part {record.tape.get('part') or 1}", []).append(record)
        checksum = manifest_master_checksum(record.path)
        if checksum:
            by_checksum.setdefault(checksum, []).append(record)
        if record.master_size:
            by_size.setdefault(record.master_size, []).append(record)
    add("tape_id", by_id)
    add("checksum", by_checksum)
    by_content: dict[str, list[SessionRecord]] = {}
    for members in by_size.values():
        if len(members) < 2:
            continue
        for record in members:
            fingerprint = quick_fingerprint(SessionPaths(record.path).master)
            if fingerprint:
                by_content.setdefault(fingerprint, []).append(record)
    add("content", by_content)
    return groups


# ------------------------------------------------------------------- removal
def trash_dir(library_root: Path | str) -> Path:
    return Path(library_root) / TRASH_NAME


def list_trash(library_root: Path | str) -> list[Path]:
    folder = trash_dir(library_root)
    try:
        return sorted(child for child in folder.iterdir() if child.is_dir())
    except OSError:
        return []


def remove_from_library(
    session_root: Path | str, confirm_name: str, allow_unbacked: bool = False, reason: str = ""
) -> Path:
    """Move a session folder into the library's trash.  Returns its new location.

    Nothing is deleted.  ``confirm_name`` must equal the folder name.  A
    session whose archive state is not backed up or verified is refused
    unless ``allow_unbacked`` is set, because it may be the only copy.
    """
    root = Path(session_root)
    if root.is_symlink() or not root.is_dir():
        raise LibraryActionError(f"The recording folder {root} does not exist.")
    if confirm_name != root.name:
        raise LibraryActionError(f"To remove this recording, confirm its exact name: {root.name}")
    if TRASH_NAME in root.parts:
        raise LibraryActionError("This recording is already in the trash.")
    record = build_record(root, probe=False)
    stored = read_json(SessionPaths(root).session, {})
    stored_state = stored.get("state") if isinstance(stored, dict) else None
    if record.recording_state == "recording" or (
        isinstance(stored_state, dict) and stored_state.get("recording") == "recording"
    ):
        # The stored state still says "recording": either a recorder is running here, or it died
        # and the recording has not been through recovery yet.  Neither should be moved.
        raise LibraryActionError(
            "This recording is still in progress, or was interrupted and has not been recovered yet. "
            "It cannot be removed."
        )
    if record.archive_state not in BACKED_UP_STATES and not allow_unbacked:
        raise LibraryActionError(
            f"'{root.name}' has no verified backup (archive state: {record.archive_state.replace('_', ' ')}). "
            "It may be the only copy. Back it up first, or explicitly allow removing an unbacked recording."
        )
    trash = trash_dir(root.parent)
    trash.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    destination = trash / f"{root.name}-{stamp}"
    counter = 1
    while destination.exists():
        counter += 1
        destination = trash / f"{root.name}-{stamp}-{counter}"
    os.rename(root, destination)  # same filesystem: atomic, no copy, no content change
    try:
        atomic_write_json(
            destination / REMOVAL_NOTE,
            {
                "schema": "capture.removal",
                "schema_version": 1,
                "original_name": root.name,
                "original_path": str(root),
                "removed_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "archive_state_at_removal": record.archive_state,
                "allowed_unbacked": bool(allow_unbacked),
                "reason": reason,
            },
        )
    except OSError:
        pass  # the move succeeded; the note is a convenience
    return destination


def _trash_entry(entry: Path | str) -> Path:
    entry = Path(entry)
    if entry.is_symlink() or not entry.is_dir() or entry.parent.name != TRASH_NAME:
        raise LibraryActionError(f"{entry} is not a removed recording in the library trash.")
    return entry


def original_name(trash_entry: Path | str) -> str:
    entry = Path(trash_entry)
    note = read_json(entry / REMOVAL_NOTE, {})
    if isinstance(note, dict) and isinstance(note.get("original_name"), str) and note["original_name"]:
        return note["original_name"]
    return entry.name


def restore_from_trash(trash_entry: Path | str, new_name: str | None = None) -> Path:
    """Move a removed session back into the library.  Refuses to replace an existing folder."""
    entry = _trash_entry(trash_entry)
    name = _check_folder_name(new_name or original_name(entry))
    destination = entry.parent.parent / name
    if destination.exists() or destination.is_symlink():
        raise LibraryActionError(f"A recording called '{name}' already exists. Restore under a different name.")
    os.rename(entry, destination)
    note, problem = read_json_checked(destination / REMOVAL_NOTE)
    if problem is None and isinstance(note, dict) and note.get("schema") == "capture.removal":
        try:
            os.unlink(destination / REMOVAL_NOTE)
        except OSError:
            pass
    return destination


def delete_permanently(trash_entry: Path | str, confirm_name: str) -> None:
    """Delete a removed session for good.  Only works inside the trash, with the exact name confirmed.

    ``confirm_name`` must be the recording's original name (or the trash
    folder's own name).  This cannot be undone.
    """
    entry = _trash_entry(trash_entry)
    if confirm_name not in (original_name(entry), entry.name):
        raise LibraryActionError(f"To delete this recording for good, confirm its exact name: {original_name(entry)}")
    shutil.rmtree(entry)


# --------------------------------------------------------------- open folder
def open_folder_command(path: Path | str) -> list[str]:
    """The command that shows a folder in the desktop file manager (a file opens its folder)."""
    path = Path(path)
    return ["xdg-open", str(path if path.is_dir() or not path.parent.is_dir() else path.parent)]
