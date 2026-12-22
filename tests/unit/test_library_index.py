import json

import pytest

from capture.library.index import CACHE_NAME, LibraryIndex, build_record, derive_states
from capture.metadata.tape import TapeMetadata, save_tape

PASSED = {
    "errors": [],
    "clean_exit": True,
    "stop": {"reason": "duration reached"},
    "capture_seconds": 60,
    "automatic_checks": "pass",
    "master": {"video": {}, "audio": {}},
}


def make_session(root, name, *, layout=2, tape=None, session=None, report=None, master=b"master-bytes", duration=None):
    folder = root / name
    folder.mkdir(parents=True)
    if master is not None:
        (folder / "master.mkv").write_bytes(master)
    if tape is not None:
        (folder / "tape.json").write_text(tape if isinstance(tape, str) else json.dumps(tape))
    if session is not None:
        (folder / "session.json").write_text(json.dumps(session))
    if report is not None:
        (folder / "report.json").write_text(json.dumps(report))
    evidence = folder / "evidence" if layout == 2 else folder
    evidence.mkdir(exist_ok=True)
    (evidence / "source.framehash").write_text("#")
    if duration is not None:
        (evidence / "master-metadata.json").write_text(json.dumps({"format": {"duration": str(duration)}}))
    return folder


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "Tapes"
    make_session(
        root,
        "Tape-001",
        layout=1,
        duration=3600,
        tape={"tape": "Xmas 1994", "started": "2026-12-20T10:00:00", "checks": "pass"},
        report=PASSED,
    )
    (root / "Tape-001" / "Xmas 1994.mp4").write_bytes(b"x" * 10)
    (root / "Tape-001" / "Xmas 1994.convert.json").write_text("{}")
    modern = make_session(
        root,
        "Tape-002",
        duration=7200,
        master=b"m" * 50,
        session={
            "schema_version": 1,
            "state": {"recording": "stopped_early", "integrity": "passed", "archive": "verified", "history": []},
        },
    )
    save_tape(
        modern,
        TapeMetadata(
            label="Tape-002",
            title="Wedding",
            recording_date="1991-03-02",
            people=["Nan"],
            location="Geelong",
            tags=["wedding", "family"],
            digitisation_date="2026-12-21",
        ),
    )
    for sub in ("edits", "derivatives", "previews", "reports"):
        (modern / sub).mkdir()
    (modern / "edits" / "programme-01.json").write_text("{}")
    (modern / "derivatives" / "programme-01.mp4").write_bytes(b"y" * 20)
    (modern / "previews" / "thumbnail.jpg").write_bytes(b"jpg")
    (modern / "reports" / "conversion-history.json").write_text(json.dumps([{"a": 1}, {"a": 2}, {"a": 3}]))
    make_session(root, "Tape-010", tape='{"tape": "bro', master=b"zz")
    (root / ".capture-trash").mkdir()
    make_session(root / ".capture-trash", "Old", tape={"tape": "Old"})
    (root / "not-a-session").mkdir()
    return root


def snapshot(records):
    return [json.dumps(record.__dict__, sort_keys=True, default=str) for record in records]


def test_both_layouts_are_discovered_and_dot_folders_ignored(library):
    records = LibraryIndex(library, probe=False).rescan()
    assert [record.folder for record in records] == ["Tape-001", "Tape-002", "Tape-010"]
    legacy, modern, broken = records
    assert legacy.layout_version == 1 and modern.layout_version == 2
    assert legacy.label == "Xmas 1994" and legacy.duration_seconds == 3600 and legacy.master_size == 12
    assert [item["name"] for item in legacy.derivatives] == ["Xmas 1994.mp4"] and legacy.conversion_count == 1
    assert legacy.tape_id == ""  # nothing saved yet, so no invented ID
    assert modern.title == "Wedding" and modern.edits == ["programme-01"] and modern.conversion_count == 3
    assert modern.thumbnail.endswith("previews/thumbnail.jpg")
    assert modern.derivatives[0]["size"] == 20 and modern.total_size > 70
    assert broken.problems and "damaged" in broken.problems[0] and broken.label == "Tape-010"


def test_states_stay_independent(library):
    legacy, modern, broken = LibraryIndex(library, probe=False).rescan()
    assert modern.states() == {
        "recording_state": "stopped_early",
        "integrity_state": "passed",
        "signal_quality_state": "unknown",
        "physical_sync_state": "unverified",
        "archive_state": "verified",
    }
    assert legacy.integrity_state == "passed" and legacy.recording_state == "complete"
    assert legacy.archive_state == "local_only"
    assert broken.integrity_state == "pending"


def test_legacy_state_derivation():
    assert derive_states(None, {"checks": "pass"}, {"automatic_checks": "incomplete", "errors": []}) | {} == {
        "recording_state": "stopped_early",
        "integrity_state": "passed",
        "signal_quality_state": "unknown",
        "physical_sync_state": "unverified",
        "archive_state": "local_only",
    }
    assert derive_states(None, None, {"automatic_checks": "fail", "errors": ["x"]})["integrity_state"] == "failed"
    assert derive_states(None, {"checks": "fail"}, None)["integrity_state"] == "failed"
    assert derive_states(None, None, None)["integrity_state"] == "pending"
    explicit = derive_states(
        {"integrity_state": "Inconclusive", "states": {"recording": "recovered"}}, {"checks": "pass"}, None
    )
    assert explicit["integrity_state"] == "inconclusive" and explicit["recording_state"] == "recovered"
    assert derive_states("garbage", ["x"], 3)["archive_state"] == "local_only"


def test_rebuild_equals_rescan_and_cache_is_disposable(library):
    index = LibraryIndex(library, probe=False)
    scanned = snapshot(index.rescan())
    assert (library / CACHE_NAME).exists()
    assert snapshot(LibraryIndex(library, probe=False).records()) == scanned  # loaded from cache alone
    assert snapshot(LibraryIndex(library, probe=False).rebuild()) == scanned
    (library / CACHE_NAME).unlink()
    assert snapshot(LibraryIndex(library, probe=False).rescan()) == scanned


def test_corrupt_cache_does_not_break_the_library(library):
    LibraryIndex(library, probe=False).rescan()
    for rubbish in ("{not json", "[]", json.dumps({"schema_version": 1, "sessions": {"Tape-001": 5, "x": {}}})):
        (library / CACHE_NAME).write_text(rubbish)
        index = LibraryIndex(library, probe=False)
        assert len(index.rescan()) == 3
    assert json.loads((library / CACHE_NAME).read_text())["schema_version"] == 1


def test_rescan_picks_up_changes_and_reuses_unchanged_records(library, monkeypatch):
    index = LibraryIndex(library, probe=False)
    index.rescan()
    built = []
    import capture.library.index as module

    original = module.build_record
    monkeypatch.setattr(
        module, "build_record", lambda folder, probe=True: built.append(folder.name) or original(folder, probe=probe)
    )
    index.rescan()
    assert built == []
    meta_root = library / "Tape-001"
    save_tape(meta_root, TapeMetadata(label="Christmas 1994", tags=["family"]))
    make_session(library, "Tape-003", tape={"tape": "New"})
    records = index.rescan()
    assert sorted(built) == ["Tape-001", "Tape-003"]
    assert index.get("Tape-001").label == "Christmas 1994" and len(records) == 4


def test_missing_sessions_are_reported_and_relocated(library, tmp_path):
    index = LibraryIndex(library, probe=False)
    index.rescan()
    elsewhere = tmp_path / "Other disk"
    elsewhere.mkdir()
    (library / "Tape-002").rename(elsewhere / "Wedding")
    assert [record.folder for record in index.rescan()] == ["Tape-001", "Tape-010"]
    (gone,) = index.missing()
    assert gone.folder == "Tape-002" and gone.missing
    assert LibraryIndex(library, probe=False).missing()[0].folder == "Tape-002"  # survives a restart
    assert index.relocate(gone, [tmp_path / "nowhere", elsewhere]) == elsewhere / "Wedding"
    assert index.filter(missing=True) == [gone] and len(index.filter(missing=None)) == 3
    index.forget("Tape-002")
    assert index.missing() == []
    assert LibraryIndex(library, probe=False).rebuild() and not LibraryIndex(library, probe=False).missing()


def test_search_filter_and_sort(library):
    index = LibraryIndex(library, probe=False)
    index.rescan()
    assert [r.folder for r in index.search("WEDDING geelong")] == ["Tape-002"]
    assert [r.folder for r in index.search("nan")] == ["Tape-002"]
    assert [r.folder for r in index.search("xmas")] == ["Tape-001"]
    assert index.search("no such thing") == [] and len(index.search("  ")) == 3
    assert [r.folder for r in index.filter(integrity_state="passed")] == ["Tape-001", "Tape-002"]
    assert [r.folder for r in index.filter(archive_state=["verified", "backed_up"])] == ["Tape-002"]
    assert [r.folder for r in index.filter(recording_state="stopped_early", integrity_state="passed")] == ["Tape-002"]
    assert [r.folder for r in index.filter(tag="Family")] == ["Tape-002"]
    assert [r.folder for r in index.filter(has_derivatives=False)] == ["Tape-010"]
    assert [r.folder for r in index.filter(has_problems=True)] == ["Tape-010"]
    assert [r.folder for r in index.sort("duration", reverse=True)] == ["Tape-002", "Tape-001", "Tape-010"]
    assert index.sort("size")[0].folder == "Tape-010"
    assert [r.folder for r in index.sort("date")] == ["Tape-002", "Tape-001", "Tape-010"]
    assert [r.display_name for r in index.sort("name")] == ["Tape-010", "Wedding", "Xmas 1994"]
    assert index.tags() == {"family": 1, "wedding": 1}
    with pytest.raises(ValueError):
        index.sort("colour")


def test_natural_name_order_and_no_writes_inside_sessions(tmp_path):
    root = tmp_path / "Tapes"
    for name in ("Tape-10", "Tape-2", "Tape-1"):
        make_session(root, name, tape={"tape": name})
    before = sorted(str(p) for p in root.rglob("*"))
    index = LibraryIndex(root, probe=False)
    index.rebuild()
    assert [r.folder for r in index.sort("name")] == ["Tape-1", "Tape-2", "Tape-10"]
    assert sorted(str(p) for p in root.rglob("*") if p.name != CACHE_NAME) == before
    assert build_record(root / "does-not-exist", probe=False).problems
