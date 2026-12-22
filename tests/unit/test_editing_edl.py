"""Edit decision lists, undo/redo and timeline arithmetic (no FFmpeg needed)."""

import json

import pytest

from capture.editing.editor import Editor
from capture.editing.edl import EditError, load_edits, validate
from capture.editing.timeline import (
    TimelineView,
    frame_to_timecode,
    next_marker,
    previous_marker,
    timecode_to_frame,
)


def editor(tmp_path, frames=1000):
    (tmp_path / "master.mkv").write_bytes(b"the master")
    return Editor.open(tmp_path, "25/1", frames)


def test_mark_in_and_out_and_trim(tmp_path):
    edit = editor(tmp_path)
    edit.add_programme(100, 400, "holiday", "Holiday 1994")
    edit.set_in("holiday", 120)
    edit.set_out("holiday", 380)
    assert edit.document.programme("holiday").ranges == ((120, 380),)
    edit.trim("holiday", lead_in=10, tail=20)
    assert edit.document.programme("holiday").ranges == ((130, 360),)
    assert edit.document.programme("holiday").frames == 230
    with pytest.raises(EditError):
        edit.set_out("holiday", 130)
    with pytest.raises(EditError):
        edit.set_out("holiday", 1001)
    with pytest.raises(EditError):
        edit.trim("holiday", lead_in=200, tail=30)


def test_undo_and_redo_restore_every_step(tmp_path):
    edit = editor(tmp_path)
    states = [edit.document]
    edit.add_programme(0, 500, "a")
    states.append(edit.document)
    edit.split_programme("a", 200, "b", "Second")
    states.append(edit.document)
    edit.add_bookmark(42, "wedding starts")
    states.append(edit.document)
    edit.cut_out("b", 300, 350)
    states.append(edit.document)
    edit.add_chapter("b", 400, "speeches")
    states.append(edit.document)
    for expected in reversed(states[:-1]):
        assert edit.undo()
        assert edit.document == expected
    assert not edit.can_undo() and edit.undo() is None
    for expected in states[1:]:
        assert edit.redo()
        assert edit.document == expected
    assert not edit.can_redo()
    edit.undo()
    edit.add_bookmark(7)
    assert not edit.can_redo(), "a new edit discards the redo history"


def test_split_tape_into_named_recordings_shares_no_frame(tmp_path):
    edit = editor(tmp_path, 900)
    made = edit.split_tape([300, 650], names=["christmas", "birthday", "school-play"], titles=["Christmas"])
    assert [p.ranges for p in made] == [((0, 300),), ((300, 650),), ((650, 900),)]
    assert sum(p.frames for p in made) == 900
    assert edit.document.programme("christmas").title == "Christmas"
    edit.undo()
    assert edit.document.programmes == ()
    with pytest.raises(EditError):
        edit.split_tape([0])
    with pytest.raises(EditError):
        edit.split_tape([10], names=["bad/name", "ok"])


def test_cut_out_and_chapters_follow_ranges(tmp_path):
    edit = editor(tmp_path)
    edit.add_programme(100, 600, "p")
    edit.add_chapter("p", 150, "one")
    edit.add_chapter("p", 320, "two")
    edit.cut_out("p", 300, 400)
    programme = edit.document.programme("p")
    assert programme.ranges == ((100, 300), (400, 600))
    assert [c.title for c in programme.chapters] == ["one"], "a chapter in the removed part goes with it"
    assert programme.output_frame(400) == 200 and programme.output_frame(350) is None
    with pytest.raises(EditError):
        edit.add_chapter("p", 350, "in the hole")
    assert validate(edit.document) == []


def test_save_reopen_and_modify(tmp_path):
    edit = editor(tmp_path)
    edit.add_programme(10, 200, "programme-01", "First")
    edit.add_programme(200, 900, "programme-02")
    edit.set_metadata("programme-02", "comment", "From the blue tape")
    edit.add_bookmark(555, "tracking wobble")
    assert edit.dirty
    edit.save()
    assert not edit.dirty
    assert sorted(p.name for p in (tmp_path / "edits").glob("*.json")) == [
        "bookmarks.json",
        "programme-01.json",
        "programme-02.json",
    ]
    stored = json.loads((tmp_path / "edits" / "programme-01.json").read_text())
    assert stored["schema_version"] == 1 and stored["ranges"] == [{"in": 10, "out": 200}]

    again = Editor.open(tmp_path)
    assert again.document == edit.document
    assert again.document.frame_rate == "25/1" and again.document.master_frames == 1000
    again.rename_programme("programme-02", "birthday")
    again.remove_programme("programme-01")
    again.save()
    names = sorted(p.name for p in (tmp_path / "edits").glob("*.json"))
    assert names == ["birthday.json", "bookmarks.json"]
    assert len(list((tmp_path / "edits" / "removed").glob("programme-0*.json"))) == 2, "old lists are kept, not deleted"
    assert (tmp_path / "master.mkv").read_bytes() == b"the master"


def test_damaged_and_foreign_edit_files_are_left_alone(tmp_path):
    edit = editor(tmp_path)
    edit.add_programme(0, 10, "good")
    edit.save()
    (tmp_path / "edits" / "broken.json").write_text("{not json")
    (tmp_path / "edits" / "future.json").write_text(json.dumps({"schema": "capture.edl", "schema_version": 99}))
    (tmp_path / "edits" / "other-tool.json").write_text(json.dumps({"hello": "world", "ranges": []}))
    loaded = load_edits(tmp_path)
    assert [p.name for p in loaded.document.programmes][:1] == ["good"]
    assert any("broken.json" in p for p in loaded.problems) and any("future.json" in p for p in loaded.problems)
    reopened = Editor.open(tmp_path)
    reopened.add_bookmark(3)
    reopened.save()
    assert (tmp_path / "edits" / "broken.json").read_text() == "{not json"
    assert (tmp_path / "edits" / "future.json").exists()


def test_unknown_keys_in_an_edit_list_survive_a_save(tmp_path):
    edit = editor(tmp_path)
    edit.add_programme(0, 10, "p")
    edit.save()
    path = tmp_path / "edits" / "p.json"
    document = json.loads(path.read_text())
    document["restoration_preset"] = "gentle"
    path.write_text(json.dumps(document))
    again = Editor.open(tmp_path)
    again.set_title("p", "Titled")
    again.save()
    assert json.loads(path.read_text())["restoration_preset"] == "gentle"


def test_names_must_be_safe_file_names(tmp_path):
    edit = editor(tmp_path)
    for bad in ("../escape", "a/b", ".hidden", "bookmarks", "x" * 200):
        with pytest.raises(EditError):
            edit.add_programme(0, 10, bad)
    edit.add_programme(0, 10, "ok")
    with pytest.raises(EditError):
        edit.add_programme(20, 30, "ok")


def test_timecode_round_trip():
    assert frame_to_timecode(0, "25/1") == "00:00:00:00"
    assert frame_to_timecode(25 * 3661 + 7, "25/1") == "01:01:01:07"
    for frame in (0, 1, 24, 25, 1499, 270_000):
        assert timecode_to_frame(frame_to_timecode(frame, "25/1"), "25/1") == frame
    assert timecode_to_frame("1:00:00", "25/1") == 1500
    assert timecode_to_frame("123", "25/1") == 123
    with pytest.raises(ValueError):
        timecode_to_frame("00:00:00:25", "25/1")


def test_timeline_zoom_keeps_the_anchor_frame_in_place():
    view = TimelineView(total_frames=270_000, width=1000)
    assert view.frame_at(0) == 0 and view.frame_at(999) > 269_000
    before = view.x_of(135_000)
    view.zoom(4, around_frame=135_000)
    assert abs(view.x_of(135_000) - before) < 1e-6
    assert abs(view.visible_frames - 67_500) < 1e-6
    for _ in range(40):
        view.zoom(2, around_frame=135_000)
    assert view.frames_per_pixel == TimelineView.MIN_FRAMES_PER_PIXEL
    assert view.frame_at(view.x_of(135_000) + 1) == 135_000, "frame-accurate at full zoom"
    view.zoom_to_fit()
    assert view.start == 0 and abs(view.visible_frames - 270_000) < 1e-6


def test_timeline_stepping_and_markers():
    view = TimelineView(total_frames=100, width=50)
    assert view.step(-1) == 0
    assert view.step(5) == 5
    assert view.seek(1000) == 99
    markers = [10, 40, 70]
    assert next_marker(10, markers) == 40 and previous_marker(10, markers) is None
    assert next_marker(70, markers) is None and previous_marker(71, markers) == 70
    view.zoom(10, around_frame=50)
    view.seek(5)
    assert view.start <= 5 < view.start + view.visible_frames, "the view follows the playhead"
