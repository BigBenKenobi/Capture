"""The persistent queue, command planning and runner helpers (no FFmpeg needed)."""

import json
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from capture.conversion import jobqueue
from capture.conversion.capabilities import Capabilities, Tools, parse_version
from capture.conversion.command import Chapter, ConversionError, JobSpec, SourceProbe, build_plan, chapters_file
from capture.conversion.jobqueue import CANCELLED, DONE, FAILED, RUNNING, WAITING, ConversionQueue, QueueError
from capture.conversion.profiles import recipe_for
from capture.conversion.recipe import SourceInfo
from capture.conversion.runner import parse_progress, publish, source_identity
from capture.restoration.audio import AudioRestoration, AudioTiming, Loudness
from capture.restoration.deinterlace import Deinterlace

TFF = SourceInfo(field_order="tff")
TOOLS = Tools("ffmpeg", "ffprobe", "vspipe")
PROBE = SourceProbe(
    duration=600.0,
    width=720,
    height=576,
    pix_fmt="yuv422p",
    sar=Fraction(16, 15),
    frame_rate=Fraction(25),
    video_codec="ffv1",
    field_order="progressive",
    colour={},
    has_audio=True,
    audio_codec="pcm_s16le",
    sample_rate=48000,
    channels=2,
)


def plan(recipe, **spec):
    job = JobSpec(Path("/tapes/Tape-001/master.mkv"), Path("/tapes/Tape-001/derivatives/out.mp4"), recipe, **spec)
    return build_plan(job, PROBE, tools=TOOLS, output=Path("/tapes/Tape-001/derivatives/out.partial.mp4"))


def after(command, flag):
    return command[command.index(flag) + 1]


# ------------------------------------------------------------------ planning


def test_the_master_is_only_ever_an_input_and_nothing_is_overwritten():
    for profile in ("preservation-copy", "lossless-edit", "restored-hq", "viewing-h264", "viewing-compatible"):
        command = list(plan(recipe_for(profile, TFF)).commands[-1])
        assert "-n" in command and "-y" not in command
        positions = [index for index, part in enumerate(command) if part == "/tapes/Tape-001/master.mkv"]
        assert positions and all(command[index - 1] == "-i" for index in positions)
        assert command[-1] == "/tapes/Tape-001/derivatives/out.partial.mp4"


def test_viewing_copy_command_carries_shape_rate_and_colour():
    result = plan(recipe_for("viewing-h265", TFF))
    command = list(result.commands[0])
    assert after(command, "-vf").startswith("setfield=tff,crop=720:568:0:0,bwdif=mode=send_field:parity=tff")
    assert after(command, "-r") == "50/1" and after(command, "-fps_mode") == "cfr"
    assert command[command.index("-c:v") + 1 : command.index("-c:v") + 6] == [
        "libx265",
        "-crf",
        "20",
        "-preset",
        "slow",
    ]
    assert "hvc1" in command and after(command, "-movflags") == "+faststart"
    assert after(command, "-colorspace") == "bt470bg" and after(command, "-color_trc") == "smpte170m"
    expected = result.expected
    assert (expected.width, expected.height, expected.sar, expected.frame_rate) == (720, 576, Fraction(16, 15), 50)
    assert not expected.interlaced and not expected.identical_to_source and expected.video_codec == "hevc"


def test_preservation_outputs_use_no_filters_at_all():
    copy = list(plan(recipe_for("preservation-copy", TFF)).commands[0])
    assert copy[copy.index("-map") : copy.index("-map") + 4] == ["-map", "0", "-c", "copy"]
    edit = plan(recipe_for("lossless-edit", TFF), start=60.0, end=120.0)
    command = list(edit.commands[0])
    assert "-vf" not in command and "-af" not in command and "-filter_complex" not in command
    assert command[command.index("-c:v") + 1] == "ffv1" and after(command, "-fps_mode") == "passthrough"
    assert (after(command, "-ss"), after(command, "-t")) == ("60.000000", "60.000000")
    assert edit.expected.identical_to_source and edit.expected.duration == 60.0
    with pytest.raises(ConversionError, match="whole master"):
        plan(recipe_for("preservation-copy", TFF), start=10.0)


def test_interlaced_h264_keeps_fields_flagged():
    recipe = replace(recipe_for("viewing-h264", SourceInfo(field_order="bff")), deinterlace=Deinterlace(method="none"))
    result = plan(recipe)
    command = list(result.commands[0])
    assert after(command, "-flags") == "+ildct+ilme" and "setfield=bff" in after(command, "-vf")
    assert "interl=1" in after(command, "-vf") and after(command, "-r") == "25/1"
    assert result.expected.interlaced and result.expected.field_order == "bff"


def test_late_audio_is_advanced_by_reading_it_from_later_in_the_master():
    recipe = replace(
        recipe_for("viewing-h264", TFF), audio_restoration=AudioRestoration(timing=AudioTiming(offset_ms=120))
    )
    command = list(plan(recipe).commands[0])
    inputs = [index for index, part in enumerate(command) if part == "-i"]
    assert len(inputs) == 2
    assert command[inputs[1] - 2 : inputs[1]] == ["-ss", "0.120000"]
    assert command[command.index("-map") : command.index("-map") + 4] == ["-map", "0:v:0", "-map", "1:a:0"]
    assert "-af" not in command
    section = list(plan(recipe, start=100.0, end=160.0).commands[0])
    assert [section[i + 1] for i, part in enumerate(section) if part == "-ss"] == ["100.000000", "100.120000"]
    assert [section[i + 1] for i, part in enumerate(section) if part == "-t"] == ["60.000000", "60.000000"]


def test_early_audio_is_delayed_with_silence():
    recipe = replace(
        recipe_for("viewing-h264", TFF), audio_restoration=AudioRestoration(timing=AudioTiming(offset_ms=-80))
    )
    command = list(plan(recipe).commands[0])
    assert command.count("-i") == 1 and after(command, "-af") == "adelay=delays=3840S:all=1"
    # Inside the tape there is real audio to use instead of silence.
    section = list(plan(recipe, start=100.0, end=160.0).commands[0])
    assert [section[i + 1] for i, part in enumerate(section) if part == "-ss"] == ["100.000000", "99.920000"]
    assert "-af" not in section


def test_loudness_is_measured_first_then_applied_from_the_stored_measurement():
    loud = AudioRestoration(loudness=Loudness(enabled=True))
    first = plan(replace(recipe_for("viewing-h264", TFF), audio_restoration=loud))
    assert first.loudness_command and first.loudness_command[-4].endswith("print_format=json")
    measured = {"input_i": -27.0, "input_tp": -4.0, "input_lra": 9.0, "input_thresh": -38.0, "target_offset": 0.3}
    settled = replace(loud, loudness=replace(loud.loudness, measured=measured))
    second = plan(replace(recipe_for("viewing-h264", TFF), audio_restoration=settled))
    assert second.loudness_command is None and "measured_I=-27" in after(list(second.commands[0]), "-af")


def test_qtgmc_runs_as_a_pipe_and_falls_back_when_unavailable():
    recipe = replace(recipe_for("viewing-h264", TFF), deinterlace=Deinterlace(method="qtgmc", rate="double"))
    job = JobSpec(Path("/t/master.mkv"), Path("/t/out.mp4"), recipe, start=4.0, end=8.0)
    fallback = build_plan(job, PROBE, tools=TOOLS, qtgmc_available=False)
    assert not fallback.piped and "bwdif" in after(list(fallback.commands[0]), "-vf")
    assert any("QTGMC is not available" in note for note in fallback.notes)
    piped = build_plan(job, PROBE, tools=TOOLS, qtgmc_available=True)
    producer, consumer = (list(command) for command in piped.commands)
    assert producer[:3] == ["vspipe", "-c", "y4m"] and producer[-1] == "-"
    script = piped.files[Path(producer[3])]
    assert "QTGMC" in script and "clip[100:200]" in script and "TFF=True" in script
    assert consumer[consumer.index("-f") : consumer.index("-f") + 4] == ["-f", "yuv4mpegpipe", "-i", "pipe:0"]
    assert "bwdif" not in after(consumer, "-vf") and "setfield" not in after(consumer, "-vf")
    assert "1:a:0" in consumer and piped.expected.frame_rate == 50


def test_chapters_are_moved_onto_the_exported_section():
    text = chapters_file([Chapter(30, "Too early"), Chapter(60, "Cake; candles=8"), Chapter(90, "")], 50.0, 100.0)
    assert text.count("[CHAPTER]") == 2
    assert "START=10000\nEND=40000\ntitle=Cake\\; candles\\=8" in text
    assert "START=40000\nEND=100000\ntitle=Chapter 2" in text
    result = plan(recipe_for("viewing-h264", TFF), start=50.0, end=150.0, chapters=(Chapter(60, "Cake"),))
    command = list(result.commands[0])
    assert after(command, "-map_chapters") == "1" and len(result.files) == 1
    assert "ffmetadata" in command


def test_bad_sections_and_bad_recipes_are_refused():
    with pytest.raises(ConversionError, match="outside"):
        plan(recipe_for("viewing-h264", TFF), start=700.0)
    with pytest.raises(ConversionError, match="outside"):
        plan(recipe_for("viewing-h264", TFF), start=20.0, end=10.0)
    with pytest.raises(ConversionError, match="field order"):
        plan(recipe_for("viewing-h264"))


def test_capabilities_explain_what_is_missing():
    limited = Capabilities(
        version_text="ffmpeg version 9.0.3", encoders=frozenset({"aac", "ffv1"}), filters=frozenset()
    )
    issues = limited.missing(recipe_for("viewing-h264", TFF))
    assert any("H.264 (x264)" in issue for issue in issues) and any("'bwdif'" in issue for issue in issues)
    assert limited.missing(recipe_for("preservation-copy", TFF)) == []
    assert Capabilities(error="FFmpeg was not found").missing(recipe_for("lossless-edit", TFF)) == [
        "FFmpeg was not found"
    ]
    assert parse_version("ffmpeg version n9.0.2-17-g2a57 Copyright") == (9, 0, 2)
    assert parse_version("ffmpeg version 6.1.1-3ubuntu5") == (6, 1, 1)


def test_progress_reports_give_speed_time_left_and_size():
    progress = parse_progress(
        {"out_time_us": "150000000", "total_size": "50000000", "speed": "2.5x", "fps": "125.0"}, 600.0
    )
    assert progress.fraction == 0.25 and progress.speed == 2.5 and progress.remaining_seconds == 180.0
    assert progress.estimated_bytes == 200_000_000 and progress.output_bytes == 50_000_000
    early = parse_progress({"out_time_us": "N/A", "speed": "N/A"}, 600.0, estimated_bytes=123)
    assert early.fraction == 0.0 and early.remaining_seconds is None and early.estimated_bytes == 123


# ------------------------------------------------------------------ queue


def make_queue(tmp_path):
    session = tmp_path / "Tape-001"
    session.mkdir(exist_ok=True)
    master = session / "master.mkv"
    master.write_bytes(b"master")
    return ConversionQueue(tmp_path / "state" / "queue.json"), master


def test_queue_survives_a_restart(tmp_path):
    queue, master = make_queue(tmp_path)
    first = queue.add(master, recipe_for("viewing-h264", TFF), name="Wedding 1994", duration=600.0)
    second = queue.add(master, recipe_for("lossless-edit", TFF), name="Wedding 1994", start=10.0, end=70.0)
    queue.set_paused(True)
    reopened = ConversionQueue(queue.path)
    assert [job.id for job in reopened.jobs] == [first.id, second.id] and reopened.paused
    assert reopened.jobs[1].spec().recipe == recipe_for("lossless-edit", TFF)
    assert (reopened.jobs[1].start, reopened.jobs[1].end) == (10.0, 70.0)
    assert json.loads(queue.path.read_text())["kind"] == "conversion-queue"
    assert not list(queue.path.parent.glob("*.tmp"))


def test_output_names_never_collide(tmp_path):
    queue, master = make_queue(tmp_path)
    recipe = recipe_for("viewing-h264", TFF)
    names = [Path(queue.add(master, recipe, name="Wedding/1994").output).name for _ in range(3)]
    assert names == ["Wedding1994.mp4", "Wedding1994 (2).mp4", "Wedding1994 (3).mp4"]
    assert all(Path(job.output).parent == master.parent / "derivatives" for job in queue.jobs)
    folder = master.parent / "derivatives"
    folder.mkdir()
    (folder / "Wedding1994 (4).mp4").touch()
    (folder / "Wedding1994 (5).partial.mp4").touch()
    assert Path(queue.add(master, recipe, name="Wedding/1994").output).name == "Wedding1994 (6).mp4"
    assert jobqueue.allocate_output(folder, "///", "mkv").name == "export.mkv"
    with pytest.raises(QueueError):
        queue.add(master, recipe_for("viewing-h264"), name="No field order")


def test_interrupted_job_restarts_and_only_its_own_partial_file_is_removed(tmp_path):
    queue, master = make_queue(tmp_path)
    job = queue.add(master, recipe_for("viewing-h264", TFF), name="Tape")
    other = queue.add(master, recipe_for("viewing-h264", TFF), name="Other")
    queue.update(job.id, state=RUNNING, progress=0.4, speed=2.0)
    folder = Path(job.output).parent
    folder.mkdir()
    partial = jobqueue.partial_path(Path(job.output))
    partial.write_bytes(b"half a file")
    bystander = folder / "Earlier export.mp4"
    bystander.write_bytes(b"keep me")

    reopened = ConversionQueue(queue.path)  # the application starts again after a crash
    restarted = reopened.get(job.id)
    assert restarted.state == WAITING and restarted.progress == 0.0 and restarted.interruptions == 1
    assert "interrupted" in restarted.notes[-1]
    assert not partial.exists() and bystander.read_bytes() == b"keep me" and master.read_bytes() == b"master"
    assert reopened.get(other.id).state == WAITING and reopened.next_waiting().id == job.id
    assert ConversionQueue(queue.path).get(job.id).interruptions == 1  # the recovery itself was saved


def test_damaged_queue_file_is_kept_aside_not_lost(tmp_path):
    queue, master = make_queue(tmp_path)
    queue.add(master, recipe_for("viewing-h264", TFF), name="Tape")
    queue.path.write_text('{"kind": "conversion-queue", "jobs": [{"id": ')
    reopened = ConversionQueue(queue.path)
    assert reopened.jobs == [] and "could not be read" in reopened.warnings[0]
    assert len(list(queue.path.parent.glob("queue.damaged-*.json"))) == 1
    reopened.add(master, recipe_for("viewing-h264", TFF), name="Tape")
    assert len(ConversionQueue(queue.path).jobs) == 1

    data = json.loads(queue.path.read_text())
    data["jobs"].append({"id": "x", "state": "sideways"})
    data["jobs"].append("nonsense")
    queue.path.write_text(json.dumps(data))
    partly = ConversionQueue(queue.path)
    assert len(partly.jobs) == 1 and "2 damaged entries" in partly.warnings[0]
    queue.path.write_text(json.dumps({**data, "schema_version": 99}))
    assert ConversionQueue(queue.path).jobs == []


def test_reorder_cancel_retry_and_remove(tmp_path):
    queue, master = make_queue(tmp_path)
    recipe = recipe_for("viewing-h264", TFF)
    a, b, c = (queue.add(master, recipe, name=name) for name in "ABC")
    queue.move(c.id, 0)
    queue.move_by(a.id, 1)
    assert [job.name for job in ConversionQueue(queue.path).jobs] == ["C", "B", "A"]
    queue.move(b.id, 99)
    assert [job.name for job in queue.jobs] == ["C", "A", "B"]

    assert queue.cancel(c.id).state == CANCELLED and queue.next_waiting().id == a.id
    queue.update(a.id, state=RUNNING)
    with pytest.raises(QueueError):
        queue.cancel(a.id)
    with pytest.raises(QueueError):
        queue.remove(a.id)
    with pytest.raises(QueueError):
        queue.retry(b.id)  # still waiting

    queue.update(a.id, state=FAILED, error="disk full", progress=0.3)
    Path(a.output).parent.mkdir()
    Path(a.output).write_bytes(b"someone else made this meanwhile")
    retried = queue.retry(a.id)
    assert retried.state == WAITING and retried.error == "" and retried.progress == 0.0
    assert Path(retried.output).name == "A (2).mp4"
    assert queue.retry(c.id).state == WAITING

    queue.update(b.id, state=DONE)
    assert queue.clear_finished() == 1 and [job.name for job in queue.jobs] == ["C", "A"]
    queue.remove(c.id)
    with pytest.raises(QueueError):
        queue.get(c.id)
    assert queue.counts()[WAITING] == 1


def test_time_and_size_estimates(tmp_path):
    queue, master = make_queue(tmp_path)
    recipe = recipe_for("viewing-h264", TFF)
    running = queue.add(master, recipe, name="A", duration=3600.0)
    queue.add(master, recipe, name="B", duration=1800.0)
    queue.add(master, recipe, name="C", start=100.0, end=700.0, duration=3600.0)
    assert queue.remaining_seconds() is None  # nothing has run yet, so no guess is offered
    queue.update(running.id, state=RUNNING, progress=0.5, speed=3.0)
    assert queue.remaining_seconds() == pytest.approx(600 + 600 + 200)
    assert queue.get(running.id).remaining_seconds() == pytest.approx(600)
    lossless = jobqueue.estimate_bytes(
        recipe_for("lossless-edit", TFF), 600, source_bytes=10_000_000_000, source_seconds=3600
    )
    assert lossless == pytest.approx(10_000_000_000 / 6)
    small = jobqueue.estimate_bytes(recipe_for("viewing-h265", TFF), 3600)
    large = jobqueue.estimate_bytes(recipe_for("viewing-h264", TFF), 3600)
    assert 500_000_000 < small < large < 6_000_000_000
    assert running.estimated_bytes > 0


def test_history_appends_and_survives_damage(tmp_path):
    path = tmp_path / "reports" / "conversion-history.json"
    jobqueue.append_history(path, {"output": {"path": "a.mp4"}})
    jobqueue.append_history(path, {"output": {"path": "b.mp4"}})
    assert [record["output"]["path"] for record in jobqueue.read_history(path)] == ["a.mp4", "b.mp4"]
    path.write_text("not json")
    jobqueue.append_history(path, {"output": {"path": "c.mp4"}})
    assert len(jobqueue.read_history(path)) == 1 and len(list(path.parent.glob("*.damaged-*"))) == 1
    assert jobqueue.read_history(tmp_path / "missing.json") == []


# ------------------------------------------------------------------ publishing


def test_publishing_never_replaces_an_existing_file(tmp_path):
    partial, final = tmp_path / "out.partial.mp4", tmp_path / "out.mp4"
    partial.write_bytes(b"new")
    publish(partial, final)
    assert final.read_bytes() == b"new" and not partial.exists()
    partial.write_bytes(b"newer")
    with pytest.raises(ConversionError, match="already exists"):
        publish(partial, final)
    assert final.read_bytes() == b"new" and partial.exists()


def test_source_identity_picks_up_a_recorded_checksum(tmp_path):
    master = tmp_path / "master.mkv"
    master.write_bytes(b"x" * 10)
    assert source_identity(master)["bytes"] == 10 and "sha256_from_manifest" not in source_identity(master)
    (tmp_path / "manifest.sha256").write_text("a" * 64 + "  master.mkv\n" + "b" * 64 + "  other.bin\n")
    assert source_identity(master)["sha256_from_manifest"] == "a" * 64
