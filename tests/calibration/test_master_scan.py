import json

import pytest

np = pytest.importorskip("numpy")

from capture.calibration import media, scan  # noqa: E402
from capture.calibration.__main__ import main  # noqa: E402
from capture.events import Timeline  # noqa: E402


def test_timestamp_gaps_are_proven_and_sized():
    stamps = [n * 0.04 for n in range(50)]
    assert scan.timestamp_events(stamps, 0.04) == []
    assert scan.timestamp_events([n * 0.040 + (0.001 if n % 3 else 0) for n in range(50)], 0.04) == [], (
        "millisecond container rounding is not a gap"
    )
    gapped = stamps[:20] + [value + 0.12 for value in stamps[20:]]
    (gap,) = scan.timestamp_events(gapped, 0.04, origin=0.0)
    assert (gap.kind, gap.severity, gap.certainty) == ("timestamp_discontinuity", "severe", "proven")
    assert gap.detail["frames_missing"] == 3
    assert gap.start == pytest.approx(0.76) and gap.end == pytest.approx(0.92)
    (backwards,) = scan.timestamp_events([0.0, 0.04, 0.08, 0.04, 0.08], 0.04)[:1]
    assert "backwards" in backwards.message


def test_blank_and_blue_need_to_last(tmp_path):
    conditions = ["normal"] * 50 + ["blank"] * 20 + ["normal"] * 50 + ["blank"] * 100 + ["blue"] * 2000
    events = scan.picture_events(conditions, fps=25.0)
    assert [(event.kind, event.start, event.end) for event in events] == [
        ("blank_video", 4.8, 8.8),
        ("blue_screen", 8.8, 88.8),
    ]
    short, long = events
    assert short.certainty == long.certainty == "suspected"
    assert short.confidence < long.confidence, "a long blank stretch is more telling than a short one"
    assert (short.severity, long.severity) == ("info", "warning")


def test_repeated_frames_from_framehash_evidence(tmp_path):
    lines = ["#format: frame checksums", "#tb 0: 1/1000000", "#tb 1: 1/48000"]
    hashes = ["a", "b", "b", "c", "d", "d", "d", "d", "e"]
    for number, value in enumerate(hashes):
        lines.append(f"0, {number * 40000}, {number * 40000}, 40000, 829440, {value * 64}")
        lines.append(f"1, {number * 1920}, {number * 1920}, 1920, 7680, same-audio-hash-is-not-a-repeat")
    path = tmp_path / "decoded.framehash"
    path.write_text("\n".join(lines) + "\n")
    events = scan.repeated_frame_events(path)
    assert [(event.start, event.detail["repeated_frames"]) for event in events] == [(0.08, 1), (0.2, 3)]
    assert all(event.kind == "repeated_frames" and event.certainty == "suspected" for event in events)
    assert events[1].severity == "warning"


@pytest.fixture(scope="module")
def tape(clips, tmp_path_factory):
    folder = tmp_path_factory.mktemp("Tape-007")
    sections = (("programme", 4), ("black", 5), ("dark", 3), ("blue", 6), ("programme", 2))
    clips("sections", sections=sections).rename(folder / "master.mkv")
    return folder


@pytest.mark.ffmpeg
def test_scan_finds_blank_blue_and_silence_but_not_a_dark_scene(tape):
    master = (tape / "master.mkv").read_bytes()
    log = scan.scan_session(tape)
    found = {(event.kind, event.start, event.end) for event in log}
    assert ("blank_video", 4.0, 9.0) in found
    assert ("blue_screen", 12.0, 18.0) in found
    assert not [event for event in log.of_kind("blank_video", "blue_screen") if event.start < 12 and event.end > 9], (
        "the dark programme section must not be reported"
    )
    silences = log.of_kind("audio_silence")
    assert [(event.start, event.end) for event in silences] == [(4.0, 9.0), (12.0, 18.0)]
    assert log.of_kind("timestamp_discontinuity") == [] and log.of_kind("audio_clipping") == []
    assert (tape / "master.mkv").read_bytes() == master, "scanning must not touch the master"
    stored = json.loads((tape / "quality-events.json").read_text())
    assert stored["timebase"] == "master" and stored["scanned"]["picture"] is True
    assert len(Timeline(tape).events()) == len(log)
    again = scan.scan_session(tape)
    assert len(Timeline(tape).events()) == len(again), "rescanning replaces the scan, it does not double it"


@pytest.mark.ffmpeg
def test_clipping_is_found_in_the_samples(clips, tmp_path):
    # The click clip peaks at 0.8 of full scale: no clipping.
    info = media.probe(clips("flash", seconds=20))
    assert [event for event in scan.scan_audio(info) if event.kind == "audio_clipping"] == []
    import subprocess

    loud = tmp_path / "loud.mkv"
    subprocess.run(
        [media.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=c=gray:s=64x48:r=25", "-f", "lavfi", "-i",
         "sine=f=200:r=48000,volume='if(between(t,2,2.5),40,0.2)':eval=frame", "-t", "5", "-ac", "2",
         "-c:v", "ffv1", "-c:a", "pcm_s16le", str(loud)],
        check=True,
    )  # fmt: skip
    (clip,) = [event for event in scan.scan_audio(media.probe(loud)) if event.kind == "audio_clipping"]
    assert clip.certainty == "proven" and clip.detail["clipped_samples_total"] > 1000
    assert clip.start == pytest.approx(2.0, abs=0.05) and clip.end == pytest.approx(2.5, abs=0.05)


@pytest.mark.ffmpeg
def test_frames_and_audio_are_read_at_exact_positions(clips):
    """Seeking must land on the requested frame: flashes sit on frames 25, 75, 125…"""
    info = media.probe(clips("flash", seconds=20))
    assert (info.fps, info.sample_rate, info.channels) == (25, 48000, 2)
    assert info.frame_count == 500
    span = media.window(info, start=2.96, length=0.2)
    assert (span.first_frame, span.frames) == (74, 5)
    levels = [float(frame.mean()) for frame in media.read_frames(info, span, width=16)]
    assert [level > 128 for level in levels] == [False, True, False, False, False]
    origin, samples = media.read_audio(info, span)
    assert origin == pytest.approx(2.94)
    first_loud = int(np.argmax(np.abs(samples[:, 0]) > 10000))
    assert origin + first_loud / 48000 == pytest.approx(3.0, abs=0.0005)
    blocks = list(media.read_audio(info, media.window(info, 0, 1.0), block_seconds=0.25))
    assert len(blocks) >= 4 and blocks[1][0] == pytest.approx(0.25)
    assert [window.start for window in media.spread_windows(info, 3, 4.0)] == [0.0, 8.0, 16.0]
    assert len(media.spread_windows(info, 3, 10.0)) == 1, "a short clip is analysed whole, not in overlapping windows"


@pytest.mark.ffmpeg
def test_unreadable_files_are_explained(tmp_path):
    with pytest.raises(media.MediaError):
        media.probe(tmp_path / "missing.mkv")
    (tmp_path / "junk.mkv").write_bytes(b"not a video")
    with pytest.raises(media.MediaError):
        media.probe(tmp_path / "junk.mkv")


# Command line -------------------------------------------------------------------------------


@pytest.mark.ffmpeg
def test_command_line_scan_events_and_bookmark(tape, tmp_path, capsys):
    assert main(["scan", str(tape)]) == 0
    assert "Blue screen" in capsys.readouterr().out
    assert main(["bookmark", str(tape), "3.5", "Nice bit"]) == 0
    report = tmp_path / "events.md"
    assert main(["events", str(tape), "--output", str(report)]) == 0
    assert "| 0:00:03.500 |  | Bookmark |" in report.read_text()
    assert main(["events", str(tape), "--output", str(report)]) == 70, "an existing report is not replaced"
    capsys.readouterr()
    assert main(["events", str(tape), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["summary"]["counts"]["bookmark"] == 1


@pytest.mark.ffmpeg
def test_command_line_field_order_and_sync(clips, tmp_path, capsys):
    session = tmp_path / "Tape-008"
    session.mkdir()
    (session / "session.json").write_text("{}")
    clips("flash", seconds=20, offset_ms=120.0).rename(session / "master.mkv")
    assert main(["sync", str(session), "--whole", "--save"]) == 1, "exit code 1 means a correction is required"
    output = capsys.readouterr().out
    assert "+120.0 ms" in output and "atrim=start=0.120000" in output
    assert json.loads((session / "session.json").read_text())["state"]["physical_sync"] == "correction_required"
    assert main(["sync", str(session), "--pair", "1.0,1.02", "--pair", "9.0,9.02", "--pair", "19.0,19.02"]) == 0
    assert main(["sync", str(session), "--pair", "nonsense"]) == 70
    capsys.readouterr()
    assert main(["field-order", str(session), "--save", "--json"]) == 2, "a flash clip has no field-order evidence"
    assert json.loads(capsys.readouterr().out)["decision"]["order"] == "unknown"
    assert main(["set-field-order", str(session), "bff"]) == 0
    capsys.readouterr()
    assert main(["field-order", str(session), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["decision"]["source"] == "tape_override"
    assert main(["field-order", str(tmp_path / "nowhere")]) == 70


def test_command_line_profiles(tmp_path, capsys):
    from capture.calibration.profiles import DeviceProfile, ProfileStore

    folder = tmp_path / "profiles"
    ProfileStore(folder).save(DeviceProfile(name="USB-Live2"))
    assert main(["profile", "list", "--folder", str(folder)]) == 0
    assert "USB-Live2: PAL" in capsys.readouterr().out
    exported = tmp_path / "live2.json"
    assert main(["profile", "export", "USB-Live2", str(exported), "--folder", str(folder)]) == 0
    assert main(["profile", "import", str(exported), "--folder", str(tmp_path / "other")]) == 0
    assert main(["profile", "import", str(exported), "--folder", str(folder)]) == 70
    assert main(["profile", "show", "Nobody", "--folder", str(folder)]) == 70
    assert main(["profile", "show", "--folder", str(folder)]) == 64
