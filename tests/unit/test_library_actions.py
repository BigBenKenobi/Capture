import hashlib
import json

import pytest

from capture.library.actions import (
    TRASH_NAME,
    LibraryActionError,
    delete_permanently,
    find_duplicates,
    list_trash,
    manifest_master_checksum,
    open_folder_command,
    quick_fingerprint,
    remove_from_library,
    rename_tape,
    restore_from_trash,
)
from capture.library.index import LibraryIndex
from capture.metadata.tape import TapeMetadata, load_tape, save_tape


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make(root, name, master=b"master" * 1000, archive=None, **tape):
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "master.mkv").write_bytes(master)
    save_tape(folder, TapeMetadata(label=name, **tape))
    if archive:
        (folder / "session.json").write_text(
            json.dumps({"schema_version": 1, "state": {"archive": archive, "recording": "complete"}})
        )
    return folder


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "Tapes"
    make(root, "Tape-001", archive="verified")
    make(root, "Tape-002", master=b"other" * 999)
    return root


def test_rename_changes_metadata_only_by_default(library):
    folder = library / "Tape-001"
    before, stat = sha(folder / "master.mkv"), (folder / "master.mkv").stat()
    assert rename_tape(folder, "  Christmas 1994 ") == folder
    assert load_tape(folder).label == "Christmas 1994"
    assert json.loads((folder / "tape.json").read_text())["tape"] == "Christmas 1994"
    after = (folder / "master.mkv").stat()
    assert sha(folder / "master.mkv") == before and (after.st_mtime_ns, after.st_ino) == (stat.st_mtime_ns, stat.st_ino)


def test_rename_folder_refuses_collisions_and_bad_names(library):
    folder = library / "Tape-001"
    before = sha(folder / "master.mkv")
    with pytest.raises(LibraryActionError, match="already exists"):
        rename_tape(folder, "Tape-002", rename_folder=True)
    assert load_tape(folder).label == "Tape-001"  # nothing changed on refusal
    for bad in ("", "a/b", "..", ".hidden"):
        with pytest.raises(LibraryActionError):
            rename_tape(folder, bad, rename_folder=True)
    moved = rename_tape(folder, "Christmas 1994", rename_folder=True)
    assert moved == library / "Christmas 1994" and not folder.exists()
    assert sha(moved / "master.mkv") == before and load_tape(moved).label == "Christmas 1994"
    with pytest.raises(LibraryActionError):
        rename_tape(library / "nope", "x")


def test_duplicates_by_tape_id_checksum_and_content(library):
    one, two = library / "Tape-001", library / "Tape-002"
    index = LibraryIndex(library, probe=False)
    assert find_duplicates(index.rescan()) == []

    copy = make(library, "Tape-001 copy", tape_id=load_tape(one).tape_id)  # same ID, same bytes
    same_bytes = make(library, "Tape-003")  # different ID, same bytes as Tape-001
    part_two = make(library, "Tape-002-part-02", master=b"p2", tape_id=load_tape(two).tape_id, part=2)
    groups = find_duplicates(index.rescan())
    assert [(g.reason, [f.rsplit("/", 1)[1] for f in g.folders]) for g in groups] == [
        ("tape_id", ["Tape-001", "Tape-001 copy"]),
        ("content", ["Tape-001", "Tape-001 copy", "Tape-003"]),
    ]
    assert not any(str(part_two) in g.folders for g in groups)  # another part of a tape is not a duplicate

    digest = "ab" * 32
    (two / "manifest.sha256").write_text(f"{digest}  master.mkv\n{'cd' * 32}  tape.json\n")
    (part_two / "manifest.sha256").write_text(f"{digest.upper()} *master.mkv\n")
    assert manifest_master_checksum(two) == digest and manifest_master_checksum(one) is None
    assert ("checksum", digest) in [(g.reason, g.key) for g in find_duplicates(index.rescan())]
    assert copy.exists() and same_bytes.exists()


def test_quick_fingerprint_sees_size_and_ends(tmp_path):
    big = bytes(3 * 1024 * 1024)
    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    a.write_bytes(big)
    b.write_bytes(big)
    c.write_bytes(big[:-1] + b"\x01")
    assert quick_fingerprint(a) == quick_fingerprint(b) != quick_fingerprint(c)
    assert quick_fingerprint(tmp_path / "missing") is None


def test_remove_needs_exact_name_and_a_backup(library):
    backed, unbacked = library / "Tape-001", library / "Tape-002"
    with pytest.raises(LibraryActionError, match="exact name"):
        remove_from_library(backed, "tape-001")
    with pytest.raises(LibraryActionError, match="only copy"):
        remove_from_library(unbacked, "Tape-002")
    assert backed.exists() and unbacked.exists() and list_trash(library) == []

    before = sha(unbacked / "master.mkv")
    trashed = remove_from_library(unbacked, "Tape-002", allow_unbacked=True, reason="bad capture")
    assert not unbacked.exists() and trashed.parent == library / TRASH_NAME
    assert sha(trashed / "master.mkv") == before
    note = json.loads((trashed / "removal.json").read_text())
    assert note["original_name"] == "Tape-002" and note["allowed_unbacked"] and note["reason"] == "bad capture"
    assert [r.folder for r in LibraryIndex(library, probe=False).rescan()] == ["Tape-001"]
    with pytest.raises(LibraryActionError):
        remove_from_library(trashed, trashed.name, allow_unbacked=True)


def test_recording_in_progress_cannot_be_removed(library):
    folder = library / "Tape-001"
    (folder / "session.json").write_text(
        json.dumps({"schema_version": 1, "state": {"recording": "recording", "archive": "verified"}})
    )
    with pytest.raises(LibraryActionError, match="in progress"):
        remove_from_library(folder, "Tape-001", allow_unbacked=True)


def test_restore_and_permanent_delete_guards(library):
    before = sha(library / "Tape-001" / "master.mkv")
    trashed = remove_from_library(library / "Tape-001", "Tape-001")
    make(library, "Tape-001", master=b"new")  # the name got reused meanwhile
    with pytest.raises(LibraryActionError, match="already exists"):
        restore_from_trash(trashed)
    restored = restore_from_trash(trashed, new_name="Tape-001 (restored)")
    assert sha(restored / "master.mkv") == before and not (restored / "removal.json").exists()
    assert load_tape(restored).label == "Tape-001"

    with pytest.raises(LibraryActionError, match="not a removed recording"):
        delete_permanently(restored, restored.name)  # live sessions can never be deleted here
    with pytest.raises(LibraryActionError):
        restore_from_trash(restored)
    trashed = remove_from_library(restored, restored.name)
    with pytest.raises(LibraryActionError, match="exact name"):
        delete_permanently(trashed, "wrong")
    assert trashed.exists()
    delete_permanently(trashed, "Tape-001 (restored)")
    assert not trashed.exists() and (library / "Tape-001" / "master.mkv").read_bytes() == b"new"


def test_open_folder_command(library):
    assert open_folder_command(library / "Tape-001") == ["xdg-open", str(library / "Tape-001")]
    assert open_folder_command(library / "Tape-001" / "master.mkv") == ["xdg-open", str(library / "Tape-001")]
