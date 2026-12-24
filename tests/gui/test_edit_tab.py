"""The Edit tab drives the editor and the verified lossless export from the window."""

import hashlib
import shutil
import subprocess
import time

import pytest

from capture.ui.edit_tab import EditTab

pytestmark = [
    pytest.mark.ffmpeg,
    pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg and ffprobe"),
]


def wait_until(qapp, condition, timeout=20.0, message="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError(f"Timed out after {timeout}s waiting for {message}")


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "captures"
    session = root / "Tape-001"
    session.mkdir(parents=True)
    subprocess.run(
        [
            *("ffmpeg", "-v", "error", "-f", "lavfi", "-i"),
            "testsrc2=size=720x576:rate=25:duration=2,format=yuv422p,setsar=16/15,setfield=tff",
            *("-f", "lavfi", "-i", "anoisesrc=color=pink:seed=3:sample_rate=48000:duration=2"),
            *("-ac", "2", "-c:v", "ffv1", "-level", "3", "-c:a", "pcm_s16le", str(session / "master.mkv")),
        ],
        check=True,
    )
    return root


@pytest.fixture
def tab(qapp, library):
    widget = EditTab(lambda: library)
    widget.ask = lambda text: True
    widget.ask_text = lambda title, label, value="": ("Speeches", True)
    yield widget
    widget.shutdown()


def opened(qapp, tab, library):
    assert tab.sessions.findData(str(library / "Tape-001")) > 0
    tab.open_session(library / "Tape-001")
    wait_until(qapp, lambda: tab.editor is not None, message="the recording to load")
    return tab.editor


def test_lists_recordings_and_opens_one(qapp, tab, library):
    editor = opened(qapp, tab, library)
    assert editor.document.master_frames == 50
    wait_until(qapp, lambda: tab.timeline.wave is not None, message="the waveform")
    wait_until(qapp, lambda: not tab.picture.pixmap().isNull(), message="the first picture")
    assert not tab.export_all.isEnabled() and not tab.save_button.isEnabled()


def test_mark_split_undo_save_and_reopen(qapp, tab, library):
    editor = opened(qapp, tab, library)
    tab.seek(5)
    tab.set_mark_in()
    tab.seek(39)
    tab.set_mark_out()
    tab.add_programme()
    assert editor.document.programme("programme-01").ranges == ((5, 40),)
    assert tab.programmes.count() == 1 and tab.selected() == "programme-01"
    tab.seek(20)
    tab.split_here()
    assert [p.ranges for p in editor.document.programmes] == [((5, 20),), ((20, 40),)]
    tab.undo()
    assert tab.programmes.count() == 1
    tab.redo()
    tab.programmes.setCurrentRow(1)
    tab.seek(30)
    tab.add_chapter()
    tab.add_bookmark()
    assert tab.save_button.isEnabled()
    assert tab.save()
    assert sorted(p.name for p in (library / "Tape-001" / "edits").glob("*.json")) == [
        "bookmarks.json",
        "programme-01.json",
        "programme-02.json",
    ]
    tab.timecode.setText("00:00:01:10")
    tab.goto_timecode()
    assert tab.playhead == 35
    tab.step(-1)
    tab.step_seconds(-1)
    assert tab.playhead == 9
    tab.jump_marker(1)
    assert tab.playhead == 20

    again = EditTab(lambda: library)
    try:
        reopened = opened(qapp, again, library)
        assert reopened.document.programmes == editor.document.programmes
        assert reopened.document.bookmarks[0].title == "Speeches"
    finally:
        again.shutdown()


def test_refused_edits_are_explained_not_raised(qapp, tab, library):
    opened(qapp, tab, library)
    tab.add_programme()
    assert "Mark an in point" in tab.status.text()
    tab.seek(10)
    tab.set_mark_out()
    tab.seek(20)
    tab.set_mark_in()
    tab.add_programme()
    assert "must be after" in tab.status.text() and tab.programmes.count() == 0
    tab.split_at_bookmarks()
    assert "bookmark" in tab.status.text()


def test_export_from_the_window_is_verified_and_leaves_the_master_alone(qapp, tab, library):
    master = library / "Tape-001" / "master.mkv"
    before = hashlib.sha256(master.read_bytes()).hexdigest()
    editor = opened(qapp, tab, library)
    editor.split_tape([25], names=["first", "second"])
    tab.rebuild_list()
    tab.update_controls()
    assert tab.export_all.isEnabled()
    tab.export_everything()
    assert tab.busy() and not tab.export_all.isEnabled()
    wait_until(qapp, lambda: not tab.busy(), timeout=60, message="the export")
    assert [r.ok for r in tab.last_results] == [True, True], [r.errors for r in tab.last_results]
    assert (library / "Tape-001" / "derivatives" / "first.mkv").exists()
    assert "verified 2" in tab.status.text()
    assert hashlib.sha256(master.read_bytes()).hexdigest() == before
    tab.export_everything()
    assert "never overwritten" in tab.status.text() and not tab.busy()


def test_unsaved_edits_are_kept_when_the_person_says_no(qapp, tab, library):
    editor = opened(qapp, tab, library)
    editor.add_programme(0, 10)
    assert tab.has_unsaved_edits()
    tab.ask = lambda text: False
    assert tab.open_session(library / "Tape-001") is False
    assert tab.editor is editor


def test_exporting_while_a_tape_records_asks_first(qapp, tab, library):
    editor = opened(qapp, tab, library)
    editor.add_programme(0, 10)
    asked = []
    tab.recording_active = lambda: True
    tab.ask = lambda text: asked.append(text) or False
    tab.export_everything()
    assert asked and "being recorded" in asked[0]
    assert not tab.busy(), "declined: nothing was started"
