"""Convert-tab workflows: queue creation, completion, cancellation and failure handling."""

import json
import shutil
import subprocess
from dataclasses import replace

import pytest
from PySide6.QtWidgets import QMessageBox

from capture.ui import convert_tab

pytestmark = [pytest.mark.ffmpeg]


def available_preset():
    """The first built-in preset this machine can really encode, or None.

    Being listed by ``ffmpeg -encoders`` is not enough: a hardware encoder is listed even
    when the machine has no such hardware, so each candidate encodes a few frames.
    """
    if not shutil.which("ffmpeg"):
        return None
    for name, settings in convert_tab.PRESETS.items():
        encoder = convert_tab.ENCODERS[settings.encoder]
        trial = ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=size=720x576:rate=25:duration=0.4"]
        trial += ["-f", "lavfi", "-i", "sine=sample_rate=48000:duration=0.4", "-pix_fmt", "yuv420p"]
        trial += ["-c:v", encoder["codec"], encoder["speed"], settings.speed, *convert_tab.AUDIO[settings.audio]]
        try:
            if subprocess.run([*trial, "-f", "null", "-"], capture_output=True, timeout=60).returncode == 0:
                return name
        except (OSError, subprocess.SubprocessError):
            continue
    return None


PRESET = available_preset()
needs_encoder = pytest.mark.skipif(PRESET is None, reason="No built-in conversion preset is supported by this FFmpeg")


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
    convert.audio.setCurrentText("FLAC (lossless)")
    convert.container.setCurrentText("MP4")
    assert "FLAC audio needs MKV" in convert.warning.text()  # shown as soon as it is chosen
    master = tmp_path / "session" / "master.mkv"
    master.parent.mkdir()
    master.write_bytes(b"")
    convert.add(master, "Tape", convert.current_settings())
    assert shown and "FLAC audio needs MKV" in shown[0]
    assert convert.jobs == []


def test_damaged_saved_settings_fall_back_to_defaults(make_window, settings):
    settings.setValue("convert_settings", '{"encoder": "H.265 (x265)", "quality": ')
    window = make_window()
    assert window.convert.current_settings() == replace(
        convert_tab.Settings(), field_order=window.convert.current_settings().field_order
    )


@needs_encoder
def test_queued_conversion_completes_and_leaves_the_master_untouched(window, wait_until, tmp_path):
    master = make_master(tmp_path / "captures" / "wedding", 2)
    before = (master.stat().st_size, master.stat().st_mtime_ns, master.read_bytes())
    convert = window.convert
    convert.preset.setCurrentText(PRESET)
    convert.set_source(master)
    convert.add_current()
    assert len(convert.jobs) == 1 and convert.jobs[0].state == "Waiting"
    assert convert.jobs[0].name == "Wedding 1994"  # taken from tape.json
    assert "Wedding 1994" in convert.queue.item(0).text()
    assert not convert.busy()

    convert.start.click()
    assert convert.busy()
    wait_until(lambda: not convert.busy(), 180, "the conversion queue to finish")

    job = convert.jobs[0]
    assert job.state == "Done", job.state
    assert job.output.exists() and job.output.stat().st_size > 0
    assert job.output.parent == master.parent and job.output.name != "master.mkv"
    recipe = json.loads((job.output.parent / f"{job.output.stem}.convert.json").read_text())
    assert recipe["schema_version"] == 1 and recipe["command"][-1] == str(job.output)
    assert "-n" in recipe["command"]  # never overwrite
    log = (job.output.parent / f"{job.output.stem}.convert.log").read_text()
    assert "Outcome: completed (exit code 0)" in log
    assert (master.stat().st_size, master.stat().st_mtime_ns, master.read_bytes()) == before
    assert convert.queue_status.text() == "All done."


@needs_encoder
def test_cancelling_a_conversion_removes_the_partial_copy_and_keeps_the_master(window, wait_until, tmp_path):
    master = make_master(tmp_path / "captures" / "long", 60)
    before = master.read_bytes()
    convert = window.convert
    convert.preset.setCurrentText(PRESET)
    convert.set_source(master)
    convert.add_current()
    convert.start.click()
    job = convert.jobs[0]
    wait_until(lambda: job.state == "Converting" and job.output.exists(), 60, "the conversion to start writing")
    convert.start.click()  # Stop
    wait_until(lambda: convert.process is None, 30, "FFmpeg to stop")
    assert not convert.busy()
    assert job.state == "Waiting"  # ready to be redone by Start queue
    assert not job.output.exists()  # no half-written copy is left looking finished
    assert master.read_bytes() == before
    assert "Outcome: cancelled" in (job.output.parent / f"{job.output.stem}.convert.log").read_text()
    assert convert.start.text() == "Start queue"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is needed")
def test_failed_conversion_reports_why_and_never_deletes_existing_files(window, wait_until, tmp_path, monkeypatch):
    master = make_master(tmp_path / "captures" / "wedding", 1)
    monkeypatch.setitem(convert_tab.ENCODERS["H.265 (x265)"], "codec", "encoder_that_is_not_installed")
    convert = window.convert
    convert.preset.setCurrentText("Archive H.265 (recommended)")
    convert.set_source(master)
    convert.add_current()
    job = convert.jobs[0]
    # A file that appears at the output path after queueing must survive a failed job.
    job.output.write_text("an earlier copy")
    convert.start.click()
    wait_until(lambda: not convert.busy(), 60, "the queue to finish")
    assert job.state.startswith("Failed: "), job.state
    assert "Encoder not found" in job.state or "encoder" in job.state.lower()
    assert job.output.read_text() == "an earlier copy"
    assert master.exists()
    log = (job.output.parent / f"{job.output.stem}.convert.log").read_text()
    assert "Outcome: failed" in log and "encoder_that_is_not_installed" in log
    assert window.crash_dialog is None
