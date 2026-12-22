"""First-run setup checks, run against a made-up computer so every outcome can be exercised."""

import json
import os
import subprocess
from collections import namedtuple
from pathlib import Path

import pytest

from capture.firstrun import checks, cli
from capture.firstrun.checks import OK, PENDING, PROBLEM, WARNING, Environment

Usage = namedtuple("Usage", "total used free")
GIB = 1024**3

ENCODERS = """Encoders:
 V..... = Video
 ------
 V....D ffv1                 FFmpeg video codec #1
 V....D libx264              libx264 H.264
 V....D libx265              libx265 H.265
 A....D aac                  AAC (Advanced Audio Coding)
 A....D flac                 FLAC
"""
FREE_ENCODERS = """Encoders:
 V....D ffv1                 FFmpeg video codec #1
 V....D libsvtav1,libsvt_av1 SVT-AV1
 A....D aac                  AAC
"""
NO_VIEWING_ENCODERS = """Encoders:
 V....D ffv1                 FFmpeg video codec #1
 A....D aac                  AAC
"""
# What `ffmpeg -encoders` prints on Fedora 45 with ffmpeg-free plus RPM Fusion's
# libavcodec-freeworld: the program and its library were configured differently, FFmpeg
# says so, and the encoders that count are the ones the library really has.
FREEWORLD_BANNER = """ffmpeg version 9.0.3 Copyright (c) 2000-2026 the FFmpeg developers
  configuration: --disable-encoders --enable-encoder=ffv1 --enable-encoder=aac --enable-libsvtav1

  WARNING: library configuration mismatch
  avcodec     configuration: --enable-gpl --enable-libx264 --enable-libx265 --enable-libsvtav1
"""
FREEWORLD_ENCODERS = """Encoders:
 V..... = Video
 A..... = Audio
 ------
 V....D ffv1                 FFmpeg video codec #1
 V....D libsvtav1            SVT-AV1(Scalable Video Technology for AV1) encoder (codec av1)
 V....D libx264              libx264 H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10 (codec h264)
 V....D libx264rgb           libx264 H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10 RGB (codec h264)
 V....D libx265              libx265 H.265 / HEVC (codec hevc)
 A....D aac                  AAC (Advanced Audio Coding)
 A....D libopus              libopus Opus (codec opus)
"""
FILTERS = """Filters:
 TS. bwdif             V->V       Deinterlace
 TSC hqdn3d            V->V       Denoise
 ..C crop              V->V       Crop
 ..C scale             V->V       Scale
"""


class Computer:
    """A fake machine: a folder standing in for /, plus canned program output."""

    def __init__(self, root):
        self.root = root
        self.tools = {"ffmpeg", "ffprobe", "v4l2-ctl", "arecord", "stdbuf"}
        self.version = "ffmpeg version 9.0.3 Copyright (c) 2000-2026 the FFmpeg developers"
        self.encoders = ENCODERS
        self.denied = set()
        self.free = 500 * GIB
        self.commands = []

    def env(self):
        return Environment(
            which=lambda name: f"/usr/bin/{name}" if name in self.tools else None,
            run=self.run,
            disk_usage=lambda path: Usage(1000 * GIB, 0, self.free),
            access=lambda path, mode: str(path) not in self.denied,
            root=self.root,
            user="sam",
        )

    def run(self, command, **kwargs):
        self.commands.append(command)
        output = {"-version": self.version, "-encoders": self.encoders, "-filters": FILTERS}.get(command[-1], "")
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

    def plug_in_usb_live2(self):
        sys_node = self.root / "sys/class/video4linux"
        for index, name in ((0, "Hauppauge USB Live 2"), (1, "Hauppauge USB Live 2")):
            (sys_node / f"video{index}").mkdir(parents=True)
            (sys_node / f"video{index}" / "name").write_text(name + "\n")
            (self.root / "dev").mkdir(exist_ok=True)
            (self.root / "dev" / f"video{index}").write_text("")
            by_id = self.root / "dev/v4l/by-id"
            by_id.mkdir(parents=True, exist_ok=True)
            (by_id / f"usb-Hauppauge_USB-Live2_0013567890-video-index{index}").symlink_to(f"../../video{index}")
        proc = self.root / "proc/asound"
        proc.mkdir(parents=True)
        (proc / "cards").write_text(
            " 0 [PCH            ]: HDA-Intel - HDA Intel PCH\n"
            "                      HDA Intel PCH at 0xa1234000 irq 150\n"
            " 2 [Live2          ]: USB-Audio - USB-Live2\n"
            "                      Hauppauge USB-Live2 at usb-0000:00:14.0-3, high speed\n"
        )
        return self

    def plug_in_webcam(self):
        node = self.root / "sys/class/video4linux/video4"
        node.mkdir(parents=True)
        (node / "name").write_text("Integrated Camera\n")
        return self


@pytest.fixture
def computer(tmp_path):
    return Computer(tmp_path / "root")


def by_id(results):
    return {result.id: result for result in results}


# ------------------------------------------------------------------ FFmpeg


def test_all_tools_present(computer):
    assert checks.check_tools(computer.env()).status == OK


def test_missing_tools_name_the_fedora_packages(computer):
    computer.tools -= {"v4l2-ctl", "ffprobe"}
    result = checks.check_tools(computer.env())
    assert result.status == PROBLEM
    assert "ffprobe" in result.summary and "v4l2-ctl" in result.summary
    assert "sudo dnf install ffmpeg-free v4l-utils" in result.action


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("ffmpeg version 9.0.3 Copyright (c) 2000-2026", (9, 0, 3)),
        ("ffmpeg version n7.1.1 Copyright", (7, 1, 1)),
        ("ffmpeg version 6.1.1-3ubuntu5 Copyright", (6, 1, 1)),
        ("ffmpeg version 8.1 Copyright", (8, 1)),
        ("ffmpeg version N-118193-g1234abcd Copyright", None),
    ],
)
def test_ffmpeg_version_parsing(line, expected):
    assert checks.parse_ffmpeg_version(line) == expected


@pytest.mark.parametrize(
    ("version", "status"),
    [("9.0.3", OK), ("7.1", OK), ("7.0.2", PROBLEM), ("6.1.1-3ubuntu5", PROBLEM), ("N-118193-gabc", WARNING)],
)
def test_ffmpeg_version_check(computer, version, status):
    computer.version = f"ffmpeg version {version} Copyright (c) the FFmpeg developers"
    result = checks.check_ffmpeg_version(computer.env())
    assert result.status == status
    if status == PROBLEM:
        assert "7.1" in result.summary and result.action


def test_ffmpeg_that_will_not_start(computer):
    env = computer.env()

    def broken(*args, **kwargs):
        raise OSError("Exec format error")

    env.run = broken
    assert checks.check_ffmpeg_version(env).status == PROBLEM


def test_ffmpeg_features_pass_and_fail(computer):
    env = computer.env()
    assert checks.check_ffmpeg_features(env, lambda **kwargs: print("ffmpeg version 9")).status == OK

    def missing(**kwargs):
        raise RuntimeError("Missing FFmpeg capabilities:\n  encoders: ffv1\n  ffmpeg option: -readrate_catchup")

    result = checks.check_ffmpeg_features(env, missing)
    assert result.status == PROBLEM
    assert result.data["missing"] == ["encoders: ffv1", "ffmpeg option: -readrate_catchup"]
    assert "-readrate_catchup" in result.details and "2 missing" in result.summary
    computer.tools.discard("ffprobe")
    assert checks.check_ffmpeg_features(computer.env(), missing).status == PROBLEM


def test_viewing_copy_encoders(computer):
    result = checks.check_conversion_encoders(computer.env())
    assert result.status == OK and result.data["video"] == ["libx265", "libx264"]


def test_fedora_ffmpeg_free_with_av1_only_warns_about_h264_and_h265(computer):
    computer.encoders = FREE_ENCODERS
    result = checks.check_conversion_encoders(computer.env())
    assert result.status == WARNING and result.data["video"] == ["libsvtav1"]
    assert "AV1" in result.summary and "RPM Fusion" in result.action


def test_stock_fedora_ffmpeg_without_viewing_encoders_is_a_warning_not_a_problem(computer):
    computer.encoders = NO_VIEWING_ENCODERS
    result = checks.check_conversion_encoders(computer.env())
    assert result.status == WARNING
    assert "Recording works" in result.summary
    assert "RPM Fusion" in result.action and "libx265" in result.details


def test_ffmpeg_free_with_freeworld_codecs_is_ready_despite_the_mismatch_warning(computer):
    """Fedora's ffmpeg program with RPM Fusion's codec library: the encoder list is what counts."""
    original = computer.run

    def run(command, **kwargs):
        result = original(command, **kwargs)
        banner = "" if "-hide_banner" in command else FREEWORLD_BANNER
        return subprocess.CompletedProcess(command, 0, stdout=result.stdout, stderr=banner)

    computer.encoders = FREEWORLD_ENCODERS
    computer.run = run
    result = checks.check_conversion_encoders(computer.env())
    assert result.status == OK
    assert {"libx264", "libx265"} <= set(result.data["video"])
    assert "mismatch" not in result.summary + result.details


def test_a_printed_mismatch_warning_is_never_read_as_a_missing_format(computer):
    """Even if FFmpeg prints its banner anyway, the warning and configure lines are ignored."""
    original = computer.run

    def run(command, **kwargs):
        result = original(command, **kwargs)
        return subprocess.CompletedProcess(command, 0, stdout=result.stdout, stderr=FREEWORLD_BANNER)

    computer.encoders = FREEWORLD_ENCODERS
    computer.run = run
    assert checks.check_conversion_encoders(computer.env()).status == OK
    computer.encoders = FREE_ENCODERS  # the library really lacks them: the banner must not hide that
    result = checks.check_conversion_encoders(computer.env())
    assert result.status == WARNING and "libavcodec-freeworld" in result.action


def test_stock_fedora_with_openh264_can_make_h264_copies(computer):
    computer.encoders = FREE_ENCODERS + " V....D libopenh264          OpenH264 H.264 (codec h264)\n"
    result = checks.check_conversion_encoders(computer.env())
    assert result.status == OK and "libopenh264" in result.data["video"]
    assert "OpenH264" in result.summary and "H.265 is not available" in result.summary
    assert result.action.startswith("Optional") and "libavcodec-freeworld" in result.action


# ------------------------------------------------------------------ devices


def test_no_device_connected_is_pending_not_a_failure(computer):
    video, audio = checks.check_video_device(computer.env()), checks.check_audio_device(computer.env())
    assert video.status == PENDING and audio.status == PENDING
    assert "Plug" in video.action


def test_a_webcam_is_not_mistaken_for_the_capture_device(computer):
    result = checks.check_video_device(computer.plug_in_webcam().env())
    assert result.status == PENDING
    assert "Integrated Camera" in result.summary and "not supported" in result.summary


def test_usb_live2_is_discovered_with_its_stable_path(computer):
    env = computer.plug_in_usb_live2().plug_in_webcam().env()
    video = checks.check_video_device(env)
    assert video.status == OK
    assert video.data["chosen"].endswith("usb-Hauppauge_USB-Live2_0013567890-video-index0")
    assert len(video.data["devices"]) == 3
    audio = checks.check_audio_device(env)
    assert audio.status == OK and audio.data["chosen"] == "hw:CARD=Live2,DEV=0"
    assert [card["id"] for card in audio.data["cards"]] == ["PCH", "Live2"]


def test_device_permission_problems_explain_the_fix(computer):
    computer.plug_in_usb_live2()
    computer.denied = {str(computer.root / "dev/video0"), str(computer.root / "dev/snd/pcmC2D0c")}
    video, audio = checks.check_video_device(computer.env()), checks.check_audio_device(computer.env())
    assert video.status == PROBLEM and "usermod -aG video sam" in video.action
    assert audio.status == PROBLEM and "usermod -aG audio sam" in audio.action
    assert "not allowed" in video.summary


# ------------------------------------------------------------------ storage


def test_output_folder_that_exists(computer, tmp_path):
    folder = tmp_path / "captures"
    folder.mkdir()
    assert checks.check_output_folder(folder, computer.env()).status == OK
    assert list(folder.iterdir()) == []  # the probe file is gone


def test_output_folder_is_not_created_by_checking(computer, tmp_path):
    folder = tmp_path / "Videos" / "Capture"
    result = checks.check_output_folder(folder, computer.env())
    assert result.status == OK and "will be created" in result.summary
    assert not folder.exists() and not folder.parent.exists()


def test_output_folder_blocked_by_a_file(computer, tmp_path):
    (tmp_path / "captures").write_text("")
    assert checks.check_output_folder(tmp_path / "captures" / "tapes", computer.env()).status == PROBLEM


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to read-only folders")
def test_output_folder_without_write_permission(computer, tmp_path):
    folder = tmp_path / "locked"
    folder.mkdir()
    folder.chmod(0o500)
    try:
        result = checks.check_output_folder(folder, computer.env())
    finally:
        folder.chmod(0o700)
    assert result.status == PROBLEM and "read-only" in result.summary


def test_output_folder_write_failure_is_reported(computer, tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(checks.tempfile, "NamedTemporaryFile", refuse)
    result = checks.check_output_folder(tmp_path, computer.env())
    assert result.status == PROBLEM and "Read-only file system" in result.details and result.action


@pytest.mark.parametrize(("free_gib", "status"), [(500, OK), (60, OK), (30, WARNING), (5, PROBLEM)])
def test_disk_capacity(computer, tmp_path, free_gib, status):
    computer.free = free_gib * GIB
    result = checks.check_disk_capacity(tmp_path / "not-yet" / "there", computer.env())
    assert result.status == status
    assert result.data["free_bytes"] == free_gib * GIB


def test_disk_capacity_when_the_drive_is_gone(computer, tmp_path):
    env = computer.env()

    def gone(path):
        raise OSError("Transport endpoint is not connected")

    env.disk_usage = gone
    assert checks.check_disk_capacity(tmp_path, env).status == PROBLEM


def test_recording_hours_matches_the_measured_rate():
    # 5.78 GB per 30 minutes measured, plus a quarter for noisy tape: about 14.4 GB an hour.
    assert checks.recording_hours(14.4e9) == pytest.approx(1.0)


# ------------------------------------------------------------------ test recording


def recorder(report, returncode=0):
    """A stand-in for ``capture record`` that writes ``report`` like the real one does."""
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if "record" in command:
            session = Path(command[command.index("--output") + 1])
            session.mkdir(parents=True)
            (session / "master.mkv").write_bytes(b"x")
            if report is not None:
                (session / "report.json").write_text(json.dumps(report))
            return subprocess.CompletedProcess(command, returncode, stdout="recorded", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    return run, calls


def test_passing_test_recording_cleans_up_after_itself(computer, tmp_path):
    env = computer.env()
    env.run, calls = recorder({"automatic_checks": "pass", "errors": []})
    folder = tmp_path / "captures"
    result = checks.test_recording(folder, env, seconds=5)
    assert result.status == OK and "does not test the capture device" in result.summary
    assert "--synthetic" in calls[0] and calls[0][calls[0].index("--duration") + 1] == "5"
    assert list(folder.iterdir()) == []


def test_hardware_test_recording_uses_the_chosen_devices(computer, tmp_path):
    env = computer.env()
    env.run, calls = recorder({"automatic_checks": "pass", "errors": []})
    result = checks.test_recording(tmp_path, env, video="/dev/v4l/by-id/x", audio="hw:CARD=Live2,DEV=0", video_input=1)
    assert result.status == OK and result.data["hardware"] is True
    command = calls[0]
    assert "--synthetic" not in command
    assert command[command.index("--video") + 1] == "/dev/v4l/by-id/x"
    assert command[command.index("--input") + 1] == "1"


@pytest.mark.parametrize(
    ("report", "code"),
    [
        ({"automatic_checks": "fail", "errors": ["Captured audio ended early."]}, 1),
        (None, 1),
        ({"automatic_checks": "pass"}, 2),
    ],
)
def test_failed_test_recording_keeps_its_files_for_diagnosis(computer, tmp_path, report, code):
    env = computer.env()
    env.run, _ = recorder(report, returncode=code)
    result = checks.test_recording(tmp_path, env)
    assert result.status == PROBLEM
    kept = Path(result.data["session"])
    assert (kept / "master.mkv").exists()
    assert str(kept.parent) in result.action
    if report and report.get("errors"):
        assert "Captured audio ended early." in result.summary


def test_test_recording_never_touches_existing_recordings(computer, tmp_path):
    existing = tmp_path / "tape-001"
    existing.mkdir()
    (existing / "master.mkv").write_bytes(b"irreplaceable")
    env = computer.env()
    env.run, _ = recorder({"automatic_checks": "pass", "errors": []})
    checks.test_recording(tmp_path, env)
    assert [path.name for path in tmp_path.iterdir()] == ["tape-001"]
    assert (existing / "master.mkv").read_bytes() == b"irreplaceable"


def test_test_recording_timeout_is_a_problem(computer, tmp_path):
    env = computer.env()

    def hang(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    env.run = hang
    assert checks.test_recording(tmp_path, env).status == PROBLEM


# ------------------------------------------------------------------ the whole run


def ok_features(monkeypatch):
    from capture.engine import preview_check

    monkeypatch.setattr(preview_check, "check_capabilities", lambda **kwargs: None)


def test_ready_computer(computer, tmp_path, monkeypatch):
    ok_features(monkeypatch)
    seen = []
    results = checks.run_checks(tmp_path, computer.plug_in_usb_live2().env(), progress=seen.append)
    assert [result.id for result in results] == [
        "tools",
        "ffmpeg_version",
        "ffmpeg_features",
        "encoders",
        "video_device",
        "audio_device",
        "output_folder",
        "disk_capacity",
    ]
    assert seen == results
    assert checks.overall(results) == OK and checks.ready_to_record(results)
    assert checks.format_text(results).rstrip().endswith("Capture is ready to record.")


def test_software_ready_but_nothing_plugged_in(computer, tmp_path, monkeypatch):
    ok_features(monkeypatch)
    results = checks.run_checks(tmp_path, computer.env())
    assert checks.overall(results) == PENDING and not checks.ready_to_record(results)
    assert "Connect the capture device" in checks.format_text(results)


def test_test_recording_waits_for_problems_to_be_fixed(computer, tmp_path, monkeypatch):
    ok_features(monkeypatch)
    computer.tools.discard("stdbuf")
    results = checks.run_checks(tmp_path, computer.env(), with_test_recording=True)
    last = results[-1]
    assert last.id == "test_recording" and last.status == PENDING and "Required programs" in last.summary
    assert not any("record" in command for command in computer.commands)
    assert "not ready to record" in checks.format_text(results)


def test_test_recording_picks_hardware_when_present(computer, tmp_path, monkeypatch):
    ok_features(monkeypatch)
    env = computer.plug_in_usb_live2().env()
    canned = env.run
    record, calls = recorder({"automatic_checks": "pass", "errors": []})
    env.run = lambda command, **kwargs: record(command, **kwargs) if "record" in command else canned(command, **kwargs)
    results = checks.run_checks(tmp_path, env, with_test_recording=True)
    assert by_id(results)["test_recording"].data["hardware"] is True
    results = checks.run_checks(tmp_path, env, with_test_recording=True, use_hardware=False)
    assert by_id(results)["test_recording"].data["hardware"] is False
    assert "--synthetic" in calls[-1]


def test_a_crashing_check_does_not_stop_the_rest(computer, tmp_path, monkeypatch):
    ok_features(monkeypatch)
    monkeypatch.setattr(checks, "check_video_device", lambda env: 1 / 0)
    results = checks.run_checks(tmp_path, computer.env())
    assert len(results) == 8
    assert any(result.id == "internal" and "ZeroDivisionError" in result.details for result in results)


def test_command_line_json_and_exit_code(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CAPTURE_CONFIG_DIR", str(tmp_path / "cfg"))
    problem = checks.CheckResult("tools", "Required programs", PROBLEM, "Missing.", action="Install.")
    fine = checks.CheckResult("tools", "Required programs", OK, "Installed.")
    monkeypatch.setattr(checks, "run_checks", lambda folder, **kwargs: [problem])
    assert cli.main(["--folder", str(tmp_path), "--json"]) == 1
    document = json.loads(capsys.readouterr().out)
    assert document["overall"] == PROBLEM and document["checks"][0]["action"] == "Install."
    monkeypatch.setattr(checks, "run_checks", lambda folder, **kwargs: [fine])
    assert cli.main([]) == 0
    assert "OK" in capsys.readouterr().out
