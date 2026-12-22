"""Repeatable failure injection for the reliability tests (plan section 2.11).

Everything here is synthetic: generated PAL-shaped picture and sound, written
with the same master settings as the recorder (FFV1 level 3 with slice CRC,
PCM, short flushed Matroska clusters, plus the framehash input audit). No
capture hardware is opened, so a pass here is not hardware verification.
"""

import hashlib
import json
import os
import resource
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
SIGNAL = (
    "testsrc2=size=720x576:rate=25,format=yuv422p,setsar=16/15[out0];"
    "aevalsrc=exprs='0.1*sin(2*PI*440*t)|0.1*sin(2*PI*660*t)':sample_rate=48000,"
    "aformat=sample_fmts=s16:channel_layouts=stereo[out1]"
)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def recorder_command(session, seconds=None, realtime=False):
    """A stand-in for the recorder's FFmpeg command: same master and audit outputs."""
    command = ["ffmpeg", "-hide_banner", "-nostats", "-loglevel", "info", "-nostdin", "-n", "-copyts"]
    if realtime:
        command += ["-re"]
    if seconds:
        command += ["-t", str(seconds)]  # An input option: it ends both outputs together.
    command += ["-f", "lavfi", "-i", SIGNAL]
    common = [
        "-pix_fmt",
        "yuv422p",
        "-fps_mode",
        "passthrough",
        "-enc_time_base:v",
        "1:1000000",
        "-c:a",
        "pcm_s16le",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-avoid_negative_ts",
        "disabled",
    ]
    command += [
        "-filter_complex",
        "[0:v]split=2[m][audit];[0:a]asplit=2[am][aa]",
        "-map",
        "[m]",
        "-map",
        "[am]",
        "-c:v",
        "ffv1",
        "-level",
        "3",
        "-slicecrc",
        "1",
        *common,
        "-cluster_time_limit",
        "100",
        "-flush_packets",
        "1",
        "-max_interleave_delta",
        "100000",
        str(Path(session) / "master.mkv"),
        "-map",
        "[audit]",
        "-map",
        "[aa]",
        "-c:v",
        "rawvideo",
        "-threads:v",
        "1",
        *common,
        "-f",
        "framehash",
        "-hash",
        "sha256",
        "-flush_packets",
        "1",
        str(Path(session) / "source.framehash"),
    ]
    return command


def write_session_json(session, command):
    (Path(session) / "session.json").write_text(
        json.dumps(
            {
                "arguments": {"synthetic": True},
                "wallclock_origin": time.time(),
                "command": command,
                "synthetic": True,
                "hardware_verified": False,
            }
        )
        + "\n"
    )


def complete_session(session, seconds=2):
    """A recording that finished normally and passed its check."""
    session = Path(session)
    session.mkdir(parents=True)
    command = recorder_command(session, seconds)
    write_session_json(session, command)
    with (session / "capture.log").open("wb") as log:
        subprocess.run(command, stderr=log, check=True, timeout=120)
    (session / "report.json").write_text(
        json.dumps(
            {
                "errors": [],
                "clean_exit": True,
                "duration_completed": True,
                "automatic_checks": "pass",
                "stop": {"reason": "duration reached", "terminated": False, "killed": False},
            }
        )
        + "\n"
    )
    return session


def start_recording(session, limit_bytes=None):
    """Start a real-time synthetic recording and return the FFmpeg process.

    ``limit_bytes`` caps every file FFmpeg may write (RLIMIT_FSIZE), which makes
    its writes fail mid-recording the way a full disk does.
    """
    session = Path(session)
    session.mkdir(parents=True)
    command = recorder_command(session, realtime=True)
    write_session_json(session, command)

    def limit():
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)  # Report the failed write instead of dying.
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit_bytes, limit_bytes))

    log = (session / "capture.log").open("wb")
    process = subprocess.Popen(
        command,
        stdout=subprocess.DEVNULL,
        stderr=log,
        start_new_session=True,
        preexec_fn=limit if limit_bytes else None,
    )
    log.close()
    return process


def wait_for_master(session, minimum_bytes=400_000, timeout=30):
    master = Path(session) / "master.mkv"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if master.exists() and master.stat().st_size >= minimum_bytes:
            return
        time.sleep(0.05)
    raise AssertionError("The synthetic recording never wrote enough master data.")


def ffmpeg_crash(session, minimum_bytes=400_000):
    """FFmpeg is killed mid-recording (SIGKILL: no trailer, no clean-up)."""
    process = start_recording(session)
    wait_for_master(session, minimum_bytes)
    process.send_signal(signal.SIGKILL)
    process.wait()
    return Path(session)


def application_crash(session):
    """The whole recorder dies: FFmpeg is killed and a marker from a dead process remains."""
    from capture.recovery import MARKER_NAME

    session = ffmpeg_crash(session)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    (session / MARKER_NAME).write_text(json.dumps({"pid": dead.pid, "process_start": 1, "boot_id": None}))
    return session


def power_cut(session, source, keep_fraction=0.6, audit_fraction=0.55):
    """Copy a session as a power cut would leave it: both files stop at arbitrary bytes."""
    session, source = Path(session), Path(source)
    session.mkdir(parents=True)
    for name, fraction in (("master.mkv", keep_fraction), ("source.framehash", audit_fraction)):
        data = (source / name).read_bytes()
        (session / name).write_bytes(data[: int(len(data) * fraction)])
    shutil.copy2(source / "session.json", session / "session.json")
    return session


def corrupt_metadata(session, names=("session.json", "report.json", "tape.json")):
    for name in names:
        (Path(session) / name).write_bytes(b'{"arguments": {"output": \x00\xff garbage')
    return Path(session)


def old(session, seconds=3600):
    """Age a session's files so the scan does not mistake it for one still recording."""
    stamp = time.time() - seconds
    for path in Path(session).iterdir():
        os.utime(path, (stamp, stamp))
    return Path(session)
