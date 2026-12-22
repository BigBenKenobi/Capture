import json
import uuid
from datetime import date

import pytest

from capture.workflow import batch as B
from capture.workflow.batch import BatchSession, next_tape_name


def make(tmp_path):
    return BatchSession(tmp_path, today=lambda: date(2026, 12, 22))


def test_numbering_skips_folders_queue_and_parts(tmp_path):
    (tmp_path / "Tape-001").mkdir()
    (tmp_path / "Tape-004-part-02").mkdir()
    (tmp_path / "Holiday").mkdir()
    assert next_tape_name(tmp_path) == "Tape-005"
    batch = make(tmp_path)
    assert batch.add().name == "Tape-005"
    assert batch.add().name == "Tape-006"
    batch.add("Tape-009")
    assert batch.next_tape_name() == "Tape-010"
    assert next_tape_name(tmp_path / "missing") == "Tape-001"


def test_numbering_pattern_is_configurable_and_persists(tmp_path):
    batch = make(tmp_path)
    batch.set_numbering("VHS ", 2)
    assert batch.add().name == "VHS 01"
    assert make(tmp_path).add().name == "VHS 02"
    with pytest.raises(ValueError):
        batch.set_numbering("a/b", 3)


def test_queue_add_remove_reorder_rename(tmp_path):
    batch = make(tmp_path)
    a, b, c = batch.add_many(["Wedding", "Christmas 1994", "School play"])
    with pytest.raises(ValueError):
        batch.add("wedding")
    batch.move(c, 0)
    assert batch.names() == ["School play", "Wedding", "Christmas 1994"]
    batch.rename(b, "Christmas 1995")
    with pytest.raises(ValueError):
        batch.rename(b, "Wedding")
    batch.remove(a)
    assert make(tmp_path).names() == ["School play", "Christmas 1995"]
    with pytest.raises(KeyError):
        batch.item("nope")


def test_restart_keeps_everything(tmp_path):
    batch = make(tmp_path)
    batch.save_template("Family VHS", {"tape_format": "VHS", "tags": ["family"], "tape_id": "x"}, default=True)
    batch.remember_capture_settings({"device": "/dev/video0", "standard": "PAL", "duration": 10800})
    item = batch.add("Wedding", metadata={"people": ["Ann"]})
    batch.mark_started(item, tmp_path / "Wedding")
    batch.mark_recorded(item, duration_seconds=3600.0, stopped_early=True)
    batch.set_step(item, "verification", B.RUNNING)

    again = make(tmp_path)
    assert json.loads(again.path.read_text())["schema_version"] == 1
    loaded = again.item(item.id)
    assert (loaded.state, loaded.duration_seconds, loaded.stopped_early) == (B.RECORDED, 3600.0, True)
    assert loaded.verification == B.PENDING  # nothing is still running after a restart
    assert again.templates == {"Family VHS": {"tape_format": "VHS", "tags": ["family"]}}
    assert again.default_template == "Family VHS"
    assert again.capture_settings["standard"] == "PAL"
    assert loaded.tape_id == item.tape_id and loaded.metadata == {"people": ["Ann"]}


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", '{"items": [{"name": 5, "part": {}}], "templates": 3}'])
def test_damaged_file_is_set_aside_or_tolerated(tmp_path, content):
    (tmp_path / B.BATCH_FILE).write_text(content)
    batch = make(tmp_path)
    if batch.load_problem:
        assert batch.items == []
        assert batch.damaged_copy is not None and batch.damaged_copy.read_text() == content
        assert ".damaged-" in batch.damaged_copy.name
    else:
        assert batch.items == [] and batch.skipped_items == 1 and batch.templates == {}
    batch.add("After")
    assert "After" in make(tmp_path).names()


def test_prepare_next_fills_metadata_and_creates_nothing(tmp_path):
    batch = make(tmp_path)
    batch.save_template("Family", {"tape_format": "VHS", "location": "Home"})
    batch.remember_capture_settings({"field_order": "tff"})
    item = batch.add("Wedding / 1991", template="Family", metadata={"location": "Church"})
    before = sorted(p.name for p in tmp_path.iterdir())
    prepared = batch.prepare_next()
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    assert prepared.item_id == item.id
    assert prepared.folder.parent == tmp_path and "/" not in prepared.folder.name
    assert not prepared.folder.exists()
    tape = prepared.tape
    assert uuid.UUID(tape["tape_id"]).version == 4
    assert tape["label"] == "Wedding / 1991"
    assert tape["digitisation_date"] == "2026-12-22"
    assert (tape["tape_format"], tape["location"]) == ("VHS", "Church")
    assert (tape["part"], tape["related_parts"]) == (1, [])
    assert prepared.capture_settings == {"field_order": "tff"}
    prepared.capture_settings["field_order"] = "bff"
    assert batch.capture_settings == {"field_order": "tff"}


def test_prepare_never_returns_an_existing_or_claimed_folder(tmp_path):
    batch = make(tmp_path)
    (tmp_path / "Wedding").mkdir()
    (tmp_path / "Wedding-2").write_text("a file, not a folder")
    item = batch.add("Wedding")
    assert batch.prepare(item).folder.name == "Wedding-3"
    other = batch.add("Other")
    batch.mark_started(other, tmp_path / "Wedding-3")  # claimed but not on disk yet
    assert batch.prepare(item).folder.name == "Wedding-4"


def test_prepare_next_auto_numbers_an_empty_queue(tmp_path):
    batch = make(tmp_path)
    assert batch.prepare_next(auto_number=False) is None
    assert batch.prepare_next().name == "Tape-001"
    assert batch.names() == ["Tape-001"]


def test_unknown_template_is_refused(tmp_path):
    batch = make(tmp_path)
    with pytest.raises(KeyError):
        batch.add("X", template="nope")
    with pytest.raises(KeyError):
        batch.apply_template("nope")
    assert batch.apply_template(None, {"a": 1}) == {"a": 1}


def test_next_tape_can_start_while_verification_is_pending(tmp_path):
    batch = make(tmp_path)
    first, second = batch.add(), batch.add()
    batch.mark_started(first, batch.prepare(first).folder)
    assert not batch.can_start_next()
    with pytest.raises(ValueError):
        batch.mark_started(first, tmp_path / "x")
    batch.mark_recorded(first, 60)
    assert first.verification == B.PENDING and batch.can_start_next()
    assert batch.prepare_next().item_id == second.id
    with pytest.raises(ValueError):
        batch.remove(first)


def test_step_flags_are_independent(tmp_path):
    batch = make(tmp_path)
    item = batch.add()
    assert (item.verification, item.conversion, item.backup) == (B.NOT_STARTED,) * 3
    batch.mark_started(item, tmp_path / "Tape-001")
    batch.mark_recorded(item)
    batch.set_step(item, "verification", B.FAILED, "hash mismatch")
    batch.set_step(item, "backup", B.DONE)
    assert (item.state, item.verification, item.conversion, item.backup) == (B.RECORDED, B.FAILED, B.PENDING, B.DONE)
    assert item.notes == {"verification": "hash mismatch"}
    with pytest.raises(ValueError):
        batch.set_step(item, "polish", B.DONE)
    with pytest.raises(ValueError):
        batch.set_step(item, "backup", "maybe")


def test_parts_share_the_tape_and_stay_in_step(tmp_path):
    batch = make(tmp_path)
    first = batch.add("Tape-001")
    batch.add("Tape-002")
    one = batch.prepare(first)
    batch.mark_started(first, one.folder)
    batch.mark_interrupted(first, "USB removed")
    two = batch.prepare_part(first)
    assert two.name == "Tape-001-part-02" and two.folder.name == "Tape-001-part-02"
    assert two.tape["tape_id"] == one.tape["tape_id"]
    assert two.tape["label"] == "Tape-001"
    assert (two.tape["part"], two.tape["part_count"], two.tape["related_parts"]) == (2, 2, ["Tape-001"])
    three = batch.prepare_part(two.item_id)
    assert three.name == "Tape-001-part-03"
    assert batch.names() == ["Tape-001", "Tape-001-part-02", "Tape-001-part-03", "Tape-002"]
    assert batch.part_metadata(first) == {
        "tape_id": first.tape_id,
        "part": 1,
        "part_count": 3,
        "related_parts": ["Tape-001-part-02", "Tape-001-part-03"],
    }
    assert batch.next_tape_name() == "Tape-003"
    assert [p.part for p in make(tmp_path).parts_of(first.tape_id)] == [1, 2, 3]


def recorded(batch, tmp_path, name, master=True):
    item = batch.add(name)
    folder = batch.prepare(item).folder
    batch.mark_started(item, folder)
    folder.mkdir()
    if master:
        (folder / "master.mkv").write_bytes(b"master")
    batch.mark_recorded(item, 100)
    return item


def test_planning_and_running_jobs(tmp_path):
    batch = make(tmp_path)
    a = recorded(batch, tmp_path, "A")
    b = recorded(batch, tmp_path, "B", master=False)
    batch.add("C")  # still queued: never planned

    jobs = batch.plan_verification()
    assert [(j["name"], j["kind"], j["master_exists"]) for j in jobs] == [
        ("A", "verification", True),
        ("B", "verification", False),
    ]
    assert jobs[0]["master"] == str(tmp_path / "A" / "master.mkv") and jobs[0]["session"] == str(tmp_path / "A")

    seen = []

    def runner(job):
        seen.append(batch.item(job["item_id"]).verification)
        if job["name"] == "B":
            raise RuntimeError("master missing")
        return {"ok": True}

    results = batch.run_jobs(jobs, runner)
    assert seen == [B.RUNNING, B.RUNNING]
    assert [r["ok"] for r in results] == [True, False]
    assert (a.verification, b.verification, b.notes["verification"]) == (B.DONE, B.FAILED, "master missing")
    assert batch.plan_verification() == []
    assert [j["name"] for j in batch.plan_verification(retry_failed=True)] == ["B"]

    conversions = batch.plan_conversion("h264-viewing")
    assert [j["preset"] for j in conversions] == ["h264-viewing"] * 2
    batch.run_jobs(conversions[:1], lambda job: True)
    assert (a.conversion, b.conversion) == (B.DONE, B.PENDING)

    backups = batch.plan_backup(tmp_path / "backup")
    assert backups[0]["destination"] == str(tmp_path / "backup" / "A")
    batch.run_jobs(backups, lambda job: False)
    assert a.backup == B.FAILED
    assert (tmp_path / "A" / "master.mkv").read_bytes() == b"master"
    assert not (tmp_path / "backup").exists()


def test_summary(tmp_path):
    batch = make(tmp_path)
    a = recorded(batch, tmp_path, "A")
    b = recorded(batch, tmp_path, "B")
    c = batch.add("C")
    batch.add("D")
    batch.set_step(a, "verification", B.DONE)
    batch.set_step(a, "conversion", B.DONE)
    batch.set_step(a, "backup", B.DONE)
    batch.set_step(b, "backup", B.FAILED)
    batch.mark_started(c, tmp_path / "C")
    batch.mark_interrupted(c, "signal lost")
    summary = batch.summary()
    counts = summary["counts"]
    assert (counts["total"], counts["queued"], counts["recorded"], counts["interrupted"]) == (4, 1, 2, 1)
    assert (counts["awaiting_verification"], counts["verified"], counts["converted"], counts["backed_up"]) == (
        1,
        1,
        1,
        1,
    )
    assert counts["failed"] == 2
    assert summary["total_recorded_seconds"] == 200
    assert "2 tapes recorded of 4." in summary["lines"]
    assert "Total recorded: 0:03:20." in summary["lines"]
    assert "B: backup failed" in summary["text"] and "C: recording interrupted" in summary["text"]
    assert [item.name for item in batch.clear_finished()] == ["A"]
    assert (tmp_path / "A" / "master.mkv").exists()
