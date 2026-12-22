"""The Calibrate tab, driven offscreen on generated clips with known answers."""

import json
import shutil
import time

import pytest
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QMouseEvent

pytest.importorskip("numpy")
pytestmark = [
    pytest.mark.ffmpeg,
    pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg and ffprobe"),
]

from capture.calibration import profiles, synthetic  # noqa: E402
from capture.metadata.session import load_session  # noqa: E402
from capture.metadata.states import PhysicalSyncState, SignalQualityState  # noqa: E402
from capture.ui.calibrate_tab import CalibrateTab  # noqa: E402

SMALL = (360, 288)


@pytest.fixture(scope="module")
def library(tmp_path_factory):
    """Three small sessions: interlaced motion, flash-and-click 120 ms late, programme with gaps."""
    root = tmp_path_factory.mktemp("captures")
    for name in ("Holiday", "Clapper", "Gaps"):
        (root / name).mkdir()
        (root / name / "session.json").write_text("{}")
    synthetic.interlaced_clip(root / "Holiday" / "master.mkv", "bff", 4, size=SMALL)
    synthetic.flash_click_clip(root / "Clapper" / "master.mkv", seconds=20, offset_ms=120.0, size=SMALL)
    synthetic.blank_sections_clip(
        root / "Gaps" / "master.mkv", [("programme", 3), ("black", 6), ("programme", 2)], size=SMALL
    )
    return root


@pytest.fixture
def tab(qapp, settings, library, tmp_path):
    widget = CalibrateTab(settings, lambda: library, profile_folder=tmp_path / "profiles")
    widget.resize(1100, 640)
    widget.show()
    yield widget
    widget.shutdown()
    widget.close()


def wait_until(qapp, condition, timeout=10.0, message="condition"):
    """Process Qt events until ``condition()`` is true."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError(f"Timed out after {timeout}s waiting for {message}")


def done(tab):
    return lambda: not tab.busy()


def test_lists_recordings_and_describes_the_chosen_one(tab, library):
    names = [tab.source.itemText(row) for row in range(tab.source.count())]
    assert set(names) == {"Choose a recording…", "Holiday", "Clapper", "Gaps"}
    tab.source.setCurrentIndex(tab.source.findText("Holiday"))
    tab.source_chosen()
    assert tab.session_folder == library / "Holiday"
    assert "360×288" in tab.about.text() and "25 frames a second" in tab.about.text()
    tab.set_recording(library / "missing.mkv")
    assert "does not exist" in tab.about.text() or "could not be read" in tab.about.text()


def test_field_order_is_measured_and_can_be_overridden_per_tape(qapp, tab, library):
    master = (library / "Holiday" / "master.mkv").read_bytes()
    tab.set_recording(library / "Holiday" / "master.mkv")
    panel = tab.field_order
    assert "Unknown" in panel.decision.text() and "needs review" in panel.decision.text()
    panel.measure()
    wait_until(qapp, done(tab), 60, "field-order measurement")
    qapp.processEvents()
    assert "Bottom field first (BFF)" in panel.measured.text() and "confidence: high" in panel.measured.text()
    assert "Field order: Bottom field first (BFF)" in panel.decision.text()
    assert "needs review" not in panel.decision.text()
    panel.choice.setCurrentIndex(panel.choice.findData("tff"))
    panel.override()
    assert "Top field first (TFF)" in panel.decision.text() and "needs review" in panel.decision.text()
    assert profiles.load_overrides(library / "Holiday").field_order == "tff"
    panel.choice.setCurrentIndex(0)
    panel.override()
    assert profiles.load_overrides(library / "Holiday").field_order is None
    assert (library / "Holiday" / "master.mkv").read_bytes() == master


def test_another_tape_does_not_inherit_the_field_order(qapp, tab, library):
    assert profiles.latest_evidence(library / "Holiday", "field-order") is not None
    tab.set_recording(library / "Clapper" / "master.mkv")
    assert "Field order: Unknown" in tab.field_order.decision.text()


def test_comparison_preview_plays_pauses_and_steps_by_field(qapp, tab, library):
    tab.set_recording(library / "Holiday" / "master.mkv")
    player = tab.field_order.player
    assert player.cursor == 0, "the first picture is shown as soon as a recording is chosen"
    tab.field_order.step(1)
    tab.field_order.step(2)
    assert player.cursor == 3
    third = player.history[player.cursor]
    tab.field_order.step(-1)
    assert player.cursor == 2 and player.history[player.cursor] != third
    tab.field_order.step(-2)
    assert player.cursor == 0
    tab.field_order.speed.setCurrentIndex(tab.field_order.speed.findData(4.0))
    tab.field_order.toggle()
    assert player.playing and tab.field_order.play.text() == "Pause"
    assert player.timer.interval() == 80, "quarter speed shows a field every 80 ms"
    shown = player.shown
    wait_until(qapp, lambda: player.shown >= shown + 5, 20, "the preview to play")
    tab.field_order.toggle()
    assert not player.playing
    tab.field_order.position.setValue(2)
    tab.field_order.reload()
    assert player.start == 2.0 and player.cursor == 0


def test_automatic_sync_measurement_is_shown_saved_and_sets_the_state(qapp, tab, library):
    session = library / "Clapper"
    tab.set_recording(session / "master.mkv")
    panel = tab.sync
    panel.measure_auto(True)
    wait_until(qapp, done(tab), 60, "sync measurement")
    qapp.processEvents()
    text = panel.result.text()
    assert "Correction required" in text and "+120.0 ms" in text and "10 cue pairs" in text
    assert load_session(session).state.physical_sync == PhysicalSyncState.UNVERIFIED, "nothing is saved until asked"
    changes = []
    tab.changed.connect(lambda: changes.append(1))
    panel.save_result()
    assert load_session(session).state.physical_sync == PhysicalSyncState.CORRECTION_REQUIRED
    assert changes and "120.0 ms earlier" in panel.applied.text()
    panel.offset.setValue(-30.0)
    panel.apply_override()
    assert profiles.load_overrides(session).audio_offset_ms == -30.0
    assert "30.0 ms later" in panel.applied.text()
    panel.offset.setValue(panel.offset.minimum())
    panel.apply_override()
    assert profiles.load_overrides(session).audio_offset_ms is None


def test_cue_pairs_can_be_picked_by_hand(qapp, tab, library):
    tab.set_recording(library / "Clapper" / "master.mkv")
    panel = tab.sync
    panel.measure_pairs()
    assert "at least one cue pair" in panel.result.text()
    for flash in (1.0, 9.0, 19.0):
        panel.at.setValue(flash - 0.04)
        panel.show_frame(round(panel.at.value() * 25))
        panel.show_frame(panel.frame + 1)  # Step onto the flash frame.
        assert panel.frame == round(flash * 25)
        assert panel.wave.peaks is not None and abs(panel.wave.start - (flash - 0.52)) < 0.03
        panel.video_picked()
        assert not panel.add.isEnabled()
        # Click the waveform where the click starts, 120 ms after the flash.
        x = panel.wave.position(flash + 0.12)
        press = QMouseEvent(
            QMouseEvent.Type.MouseButtonPress,
            QPointF(x, 20),
            panel.wave.mapToGlobal(QPointF(x, 20)),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        panel.wave.mousePressEvent(press)
        assert panel.add.isEnabled() and "late" in panel.cues.text()
        panel.add_pair()
    assert panel.pairs.count() == 3
    panel.measure_pairs()
    assert "Correction required" in panel.result.text()
    assert abs(panel.measurement.offset_ms - 120.0) < 3, "a click placed to the pixel lands within a few ms"
    assert {pair.source for pair in panel.measurement.pairs} == {"manual"}


def test_timeline_scan_jump_bookmark_and_export(qapp, tab, library, tmp_path):
    session = library / "Gaps"
    tab.set_recording(session / "master.mkv")
    panel = tab.timeline
    assert panel.list.count() == 0 and "unknown" in panel.summary.text()
    panel.scan()
    wait_until(qapp, done(tab), 60, "the scan")
    qapp.processEvents()
    labels = [panel.list.item(row).text() for row in range(panel.list.count())]
    assert any("Blank picture" in label and "0:00:03.000 – 0:00:09.000" in label for label in labels)
    assert any("Audio silence" in label for label in labels)
    assert load_session(session).state.signal_quality == SignalQualityState.CLEAN
    panel.neighbour(1)
    assert panel.time == 3.0 and panel.bar.cursor == 3.0
    assert panel.still.pixmap() is not None and not panel.still.pixmap().isNull()
    panel.jump(1.5)
    panel.add_bookmark("Opening titles")
    assert any("Bookmark" in panel.list.item(row).text() for row in range(panel.list.count()))
    panel.filter.setCurrentIndex(panel.filter.findData("severe"))
    remaining = [panel.list.item(row).text() for row in range(panel.list.count())]
    assert len(remaining) == 1 and "Opening titles" in remaining[0], "bookmarks stay visible under any filter"
    report = panel.export(tmp_path / "events.csv")
    assert "Opening titles" in report.read_text()
    panel.list.setCurrentRow(0)
    panel.remove_bookmark()
    assert panel.list.count() == 0
    panel.filter.setCurrentIndex(0)
    assert panel.list.count() == len(labels)
    assert json.loads((session / "bookmarks.json").read_text())["events"] == []


def test_device_profile_is_saved_from_a_tape_exported_and_imported(qapp, tab, library, tmp_path, settings):
    panel = tab.profiles
    tab.set_recording(library / "Gaps" / "master.mkv")
    assert panel.save_from_tape("USB-Live2 composite") is None
    assert "nothing was stored" in panel.status.text()
    tab.set_recording(library / "Holiday" / "master.mkv")
    profile = panel.save_from_tape("USB-Live2 composite")
    assert profile.field_order.order == "bff" and profile.field_order.method == "analysis"
    assert profile.capture_settings["width"] == 360
    assert "Bottom field first (BFF)" in panel.detail.text()
    tab.set_recording(library / "Clapper" / "master.mkv")
    profile = panel.save_from_tape("USB-Live2 composite")
    assert profile.audio.offset_ms == pytest.approx(120.0, abs=0.5), "the saved sync measurement is added"
    assert profile.field_order.order == "bff", "and the field order from the other tape is kept"
    # Until the profile is put in use, a tape with no evidence stays unknown.
    assert tab.field_order.show_decision().order == "unknown"
    panel.use()
    assert settings.value("calibration/device_profile") == "USB-Live2 composite"
    decision = tab.field_order.show_decision()
    assert (decision.order, decision.source, decision.needs_review) == ("bff", "device_profile", True)
    exported = tmp_path / "live2.json"
    panel.export_profile(exported)
    assert json.loads(exported.read_text())["name"] == "USB-Live2 composite"
    panel.delete(confirmed=True)
    assert panel.list.count() == 0
    panel.import_profile(exported)
    assert panel.list.count() == 1 and "Imported" in panel.status.text()
    panel.import_profile(exported)
    assert "already exists" in panel.status.text()


def test_main_window_has_the_calibrate_tab(qapp, settings):
    from PySide6.QtWidgets import QTabWidget

    from capture.ui.main_window import MainWindow

    window = MainWindow(settings)
    try:
        tabs = window.findChild(QTabWidget)
        assert "Calibrate" in [tabs.tabText(index) for index in range(tabs.count())]
        assert window.calibrate.source.count() >= 1
    finally:
        window.record.shutdown()
        window.convert.shutdown()
        window.calibrate.shutdown()
