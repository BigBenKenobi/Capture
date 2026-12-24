"""Convert-tab workflows: profiles, the persistent queue, completion, cancellation and failures."""

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtWidgets import QMessageBox

from capture.conversion import jobqueue
from capture.conversion.jobqueue import ConversionQueue
from capture.conversion.profiles import PROFILES, recipe_for
from capture.conversion.recipe import SourceInfo
from capture.ui import conversion_tab

pytestmark = [pytest.mark.ffmpeg, pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is needed")]

# Lossless FFV1 + PCM: every FFmpeg build can encode it, so these run on any machine.
PROFILE = "restored-hq"


def make_master(folder, seconds):
    """A small lossless master in a session folder (generated picture and tone)."""
    folder.mkdir(parents=True)
    master = folder / "master.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", f"testsrc2=size=720x576:rate=25:duration={seconds}"]
        + ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={seconds}", "-ac", "2"]
        + ["-c:v", "ffv1", "-level", "3", "-pix_fmt", "yuv422p", "-c:a", "pcm_s16le", str(master)],
        check=True,
        timeout=120,
    )
    (folder / "tape.json").write_text(json.dumps({"schema_version": 1, "tape": "Wedding 1994"}))
    return master


def choose(convert, profile=PROFILE, field_order="tff"):
    convert.profile.setCurrentIndex(convert.profile.findData(profile))
    convert.field.setCurrentIndex(convert.field.findData(field_order))


def test_every_profile_is_offered_and_fills_the_controls(window):
    convert = window.convert
    assert [convert.profile.itemData(i) for i in range(convert.profile.count())] == list(PROFILES)
    for profile in PROFILES:
        choose(convert, profile)
        # "Custom" starts as a copy of the H.264 viewing copy, so it reads as that until something changes.
        shown = "viewing-h264" if profile == "custom" else profile
        assert convert.recipe == recipe_for(shown, convert.recipe.source), profile
        assert convert.warning.text() == "" or "FFmpeg has no" in convert.warning.text()
        assert convert.picture_page.isEnabled() == (not convert.recipe.passthrough())
    # Changing one setting turns the profile into "Custom export settings".
    choose(convert, "viewing-h264")
    convert.widgets["video.quality"].setValue(22)
    assert convert.profile.currentData() == "custom" and convert.recipe.video.quality == 22


def test_adding_without_a_master_asks_for_one(window, monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "information", lambda *arguments: shown.append(arguments[1]))
    window.convert.add_current()
    assert shown == ["No master"]
    assert window.convert.jobs == []


def test_invalid_settings_are_explained_and_not_queued(window, monkeypatch, tmp_path):
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *arguments: shown.append(arguments[2]))
    convert = window.convert
    choose(convert, "viewing-h264")
    audio = convert.widgets["audio.codec"]
    audio.setCurrentIndex(audio.findData("flac"))
    assert "FLAC (lossless) audio needs MKV" in convert.warning.text()  # shown as soon as it is chosen
    master = tmp_path / "session" / "master.mkv"
    master.parent.mkdir()
    master.write_bytes(b"")
    assert convert.add(master, "Tape", convert.recipe) is None
    assert shown and "FLAC (lossless) audio needs MKV" in shown[0]
    assert convert.jobs == []


def test_unknown_field_order_is_never_guessed(window, tmp_path):
    master = make_master(tmp_path / "captures" / "unknown", 1)
    convert = window.convert
    choose(convert, PROFILE, "auto")
    convert.set_source(master)
    assert convert.recipe.source.field_order == "unknown"
    assert "field order is not known yet" in convert.warning.text()
    assert "not known yet" in convert.field.itemText(0)
    convert.field.setCurrentIndex(convert.field.findData("bff"))
    assert convert.recipe.source.field_order == "bff" and "field order" not in convert.warning.text()
    # A recording's own measurement is used when it is clear-cut.
    (master.parent / "report.json").write_text(
        json.dumps({"master": {"field_order": {"idet_counts": {"tff": 900, "bff": 2}}}})
    )
    convert.set_source(master)
    assert convert.field.currentData() == "auto" and convert.recipe.source.field_order == "tff"


def test_damaged_saved_settings_fall_back_to_the_default_profile(make_window, settings):
    settings.setValue("convert_recipe", '{"kind": "conversion-recipe", "video": ')
    window = make_window()
    assert window.convert.recipe == recipe_for("viewing-h264", window.convert.recipe.source)
    assert window.crash_dialog is None


def test_settings_and_restoration_controls_round_trip(make_window, monkeypatch):
    first = make_window().convert
    choose(first, "viewing-h265")
    first.widgets["video_restoration.denoise.chroma_spatial"].setValue(3.0)
    first.widgets["video_restoration.levels.saturation"].setValue(1.2)
    first.widgets["audio_restoration.hum.enabled"].setChecked(True)
    first.widgets["audio_restoration.timing.offset_ms"].setValue(80.0)
    recipe = first.recipe
    assert recipe.video_restoration.denoise.chroma_spatial == 3.0 and recipe.audio_restoration.hum.enabled
    first.reset_group("video_restoration", "denoise")
    assert not first.recipe.video_restoration.denoise.any() and first.recipe.video_restoration.levels.saturation == 1.2

    # Presets: apply a built-in one (timing is the tape's, so it is kept), then save our own.
    first.preset.setCurrentIndex(first.preset.findData("VHS light clean"))
    first.apply_preset()
    assert first.recipe.video_restoration.mask.bottom == 8 and first.recipe.audio_restoration.timing.offset_ms == 80.0
    monkeypatch.setattr(conversion_tab.QInputDialog, "getText", lambda *arguments: ("Grandad", True))
    first.save_preset()
    assert first.preset.findData("Grandad") >= 0

    second = make_window().convert
    assert second.recipe.video == first.recipe.video
    assert second.recipe.video_restoration == first.recipe.video_restoration
    assert second.recipe.source.field_order == "unknown"  # never remembered from the previous tape
    assert second.preset.findData("Grandad") >= 0


def test_queued_conversion_completes_and_leaves_the_master_untouched(window, wait_until, tmp_path):
    master = make_master(tmp_path / "captures" / "wedding", 2)
    before = (master.stat().st_size, master.stat().st_mtime_ns, master.read_bytes())
    convert = window.convert
    choose(convert)
    convert.set_source(master)
    choose(convert)
    convert.add_current()
    assert len(convert.jobs) == 1 and convert.jobs[0].state == "waiting"
    assert convert.jobs[0].name == "Wedding 1994"  # taken from tape.json
    assert "Wedding 1994" in convert.queue.item(0).text() and "Waiting" in convert.queue.item(0).text()
    assert not convert.busy() and "Press Start queue" in convert.queue_status.text()

    convert.start.click()
    wait_until(lambda: convert.jobs[0].state not in ("waiting", "running"), 180, "the conversion queue to finish")

    job = convert.jobs[0]
    output = Path(job.output)
    assert job.state == "done", (job.state, job.error)
    assert output.exists() and output.stat().st_size > 0
    assert output.parent == master.parent / "derivatives" and output.name == "Wedding 1994.mkv"
    record = json.loads((output.parent / "Wedding 1994.convert.json").read_text())
    assert record["schema_version"] == 2 and record["plan"]["commands"][0][-1] == str(output)
    assert "-n" in record["plan"]["commands"][0]  # never overwrite
    assert record["validation"]["passed"] and record["master_unchanged"]
    assert "# Outcome: completed" in (output.parent / "Wedding 1994.convert.log").read_text()
    assert (master.stat().st_size, master.stat().st_mtime_ns, master.read_bytes()) == before
    wait_until(lambda: convert.queue_status.text() == "All done.", 10, "the status line")
    assert "Done" in convert.queue.item(0).text()
    history = jobqueue.read_history(master.parent / "reports" / "conversion-history.json")
    assert len(history) == 1


def test_pausing_and_cancelling_removes_the_partial_copy_and_keeps_the_master(window, wait_until, tmp_path):
    master = make_master(tmp_path / "captures" / "long", 60)
    before = master.read_bytes()
    convert = window.convert
    convert.set_source(master)
    choose(convert)
    estdif = convert.widgets["deinterlace.method"]
    estdif.setCurrentIndex(estdif.findData("estdif"))  # the slowest built-in, so there is time to act
    job = convert.add_current()
    partial = jobqueue.partial_path(Path(job.output))
    convert.start.click()
    wait_until(lambda: job.state == "running" and partial.exists() and job.progress > 0, 60, "the conversion to start")
    assert convert.busy() and convert.start.text() == "Pause"

    convert.start.click()  # Pause: FFmpeg is frozen, nothing is lost
    assert not convert.busy() and convert.start.text() == "Start queue"
    assert job.state == "running" and partial.exists()

    convert.queue.setCurrentRow(0)
    convert.cancel_selected()
    wait_until(lambda: job.state == "cancelled", 30, "FFmpeg to stop")
    assert not Path(job.output).exists() and not partial.exists()  # no half-written copy is left behind
    assert master.read_bytes() == before
    assert "# Outcome: cancelled" in Path(job.output).with_name("Wedding 1994.convert.log").read_text()

    convert.retry_selected()
    assert job.state == "waiting"
    convert.remove_selected()
    assert convert.jobs == []


def test_failed_conversion_reports_why_and_never_deletes_existing_files(window, wait_until, tmp_path):
    master = make_master(tmp_path / "captures" / "wedding", 1)
    convert = window.convert
    convert.set_source(master)
    choose(convert)
    job = convert.add_current()
    # A file that appears at the output path after queueing must survive a failed job.
    output = Path(job.output)
    output.parent.mkdir(exist_ok=True)
    output.write_text("an earlier copy")
    convert.start.click()
    wait_until(lambda: job.state == "failed", 60, "the queue to finish")
    assert "already exists" in job.error and "Failed" in convert.describe(job)
    assert output.read_text() == "an earlier copy"
    assert master.exists()
    wait_until(lambda: "failed" in convert.queue_status.text(), 10, "the status line")
    assert window.crash_dialog is None


def test_the_queue_is_still_there_after_restarting_the_application(make_window, tmp_path):
    master = make_master(tmp_path / "captures" / "wedding", 1)
    first = make_window().convert
    first.set_source(master)
    choose(first)
    first.add_current()
    first.add_current()
    first.queue.setCurrentRow(1)
    first.move_selected(-1)
    names = [Path(job.output).name for job in first.jobs]
    assert names == ["Wedding 1994 (2).mkv", "Wedding 1994.mkv"]
    # A crash mid-job: the saved queue says "running".
    first.jobs_queue.update(first.jobs[0].id, state="running", progress=0.5)

    second = make_window().convert
    assert [Path(job.output).name for job in second.jobs] == names
    assert [job.state for job in second.jobs] == ["waiting", "waiting"] and second.jobs[0].interruptions == 1
    assert second.queue.count() == 2 and not second.busy()
    assert isinstance(second.jobs_queue, ConversionQueue)


def test_auto_convert_queues_a_verified_recording_only_when_its_field_order_is_known(window, wait_until, tmp_path):
    convert = window.convert
    choose(convert, PROFILE, "auto")
    convert.auto.setChecked(True)
    unknown = make_master(tmp_path / "captures" / "unknown", 1)
    convert.recorded(unknown.parent, True)
    assert convert.jobs == [] and "skipped" in convert.queue_status.text()

    known = make_master(tmp_path / "captures" / "known", 1)
    (known.parent / "report.json").write_text(
        json.dumps({"master": {"field_order": {"idet_counts": {"tff": 0, "bff": 700}}}})
    )
    convert.recorded(known.parent, False)  # a recording that failed verification is not converted
    assert convert.jobs == []
    convert.recorded(known.parent, True)
    assert len(convert.jobs) == 1 and convert.jobs[0].spec().recipe.source.field_order == "bff"
    wait_until(lambda: convert.jobs[0].state == "done", 120, "the automatic conversion")
    assert convert.jobs[0].spec().source == known and SourceInfo().field_order == "unknown"


def test_previews_render_for_a_chosen_master(window, tmp_path, wait_until):
    master = make_master(tmp_path / "captures" / "preview", 2)
    convert = window.convert
    convert.set_source(master)
    choose(convert, "viewing-h264")
    convert.render_preview()
    assert "preview" in convert.background_tasks, "FFmpeg runs off the window's thread"
    wait_until(lambda: not convert.background_tasks, 60, "the preview pictures")
    assert convert.before.picture is not None and convert.after.picture is not None
    convert.preview_mode.setCurrentText("Split screen")
    convert.after.show_picture(None)
    convert.render_preview()
    convert.render_preview()  # asked again while drawing: drawn once more afterwards, never two at once
    wait_until(lambda: not convert.background_tasks and convert.after.picture is not None, 60, "the split preview")
    assert convert.before.isHidden()
    convert.check_clipping()
    assert "Measuring" in convert.audio_note.text()
    wait_until(lambda: "levels" not in convert.background_tasks, 60, "the level check")
    assert "No clipping detected" in convert.audio_note.text()


def test_a_missing_x264_is_replaced_by_openh264_and_the_tab_says_so(window, tmp_path, monkeypatch):
    convert = window.convert
    encoders = (convert.runner.capabilities.encoders - {"libx264"}) | {"libopenh264"}
    monkeypatch.setattr(convert.runner, "capabilities", replace(convert.runner.capabilities, encoders=encoders))
    convert.set_source(make_master(tmp_path / "Tape-001", 1))
    choose(convert, "viewing-h264")
    assert convert.warning.text() == ""
    assert "OpenH264" in convert.note.text() and "bigger" in convert.note.text()
    # The profile shown stays the one chosen; the queued job names the encoder that will really run.
    assert convert.profile.currentData() == "viewing-h264" and convert.recipe.video.codec == "libx264"
    job = convert.add_current()
    assert job.recipe["video"]["codec"] == "libopenh264" and job.recipe["profile"] == "viewing-h264"
    assert "OpenH264" in convert.describe(job)
    # H.265 has no stand-in: the reason and the way to get it are shown instead.
    monkeypatch.setattr(
        convert.runner, "capabilities", replace(convert.runner.capabilities, encoders=encoders - {"libx265"})
    )
    choose(convert, "viewing-h265")
    assert "H.265" in convert.warning.text() and "RPM Fusion" in convert.warning.text()


def test_queue_recording_returns_the_job_or_the_reason_without_a_dialog(window, tmp_path):
    convert = window.convert
    choose(convert, "viewing-h264", "auto")
    unknown = tmp_path / "Tape-001"
    make_master(unknown, 1)
    job, reason = convert.queue_recording(unknown, start=False)
    assert job is None and "field order" in reason and convert.jobs == []
    choose(convert, "preservation-copy", "auto")  # Nothing is deinterlaced, so no field order is needed.
    job, reason = convert.queue_recording(unknown, start=False)
    assert reason == "" and convert.jobs == [job] and Path(job.source) == unknown / "master.mkv"
    missing, reason = convert.queue_recording(tmp_path / "Tape-404", start=False)
    assert missing is None and reason
