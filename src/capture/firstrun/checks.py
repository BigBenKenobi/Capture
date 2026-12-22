"""First-run setup checks (plan section 6.2).

Each check answers one question about the computer, in plain language, and says what to do
when the answer is no. The checks only look; none of them changes the system, and the only
check that writes anything is the optional test recording, which records a few seconds into
a new folder of its own and removes that folder again when the recording passes.

Nothing here imports Qt, so the same checks back the ``capture setup-check`` command and
the first-run window.

Statuses:

``ok``       ready.
``warning``  Capture works, but something optional is missing or worth knowing.
``problem``  recording will not work until this is fixed.
``pending``  cannot be judged yet, for example because no capture device is connected.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

OK, WARNING, PROBLEM, PENDING = "ok", "warning", "problem", "pending"
_ORDER = {OK: 0, PENDING: 1, WARNING: 2, PROBLEM: 3}

MINIMUM_FFMPEG = (7, 1)  # the first release with -readrate_catchup, which the recorder needs
# Measured on the USB-Live2: 5.78 GB per 30 minutes of PAL FFV1 + PCM; noisy tape compresses worse.
MASTER_BYTES_PER_SECOND = 3.2e6
ESTIMATE_MARGIN = 1.25
FULL_TAPE_HOURS = 4.0  # an E-240 cassette
SUPPORTED_DEVICE = "USB-Live2"

SYSTEM_TOOLS = {
    "ffmpeg": "ffmpeg-free",
    "ffprobe": "ffmpeg-free",
    "v4l2-ctl": "v4l-utils",
    "arecord": "alsa-utils",
    "stdbuf": "coreutils",
}
# What the Convert tab can use: (encoder, what it is for).
VIEWING_ENCODERS = (
    ("libx265", "H.265 viewing copies"),
    ("libx264", "H.264 viewing copies"),
    ("libopenh264", "H.264 viewing copies where x264 is missing"),
    ("libsvtav1", "AV1 viewing copies"),
    ("hevc_nvenc", "fast H.265 on NVIDIA graphics cards"),
)
AUDIO_ENCODERS = (("aac", "AAC sound"), ("libopus", "Opus sound"), ("flac", "FLAC sound"))
CONVERSION_FILTERS = ("bwdif", "hqdn3d", "crop", "scale")


@dataclass
class CheckResult:
    id: str
    title: str
    status: str
    summary: str
    action: str = ""  # what the person can do about it, in plain language
    details: str = ""  # technical detail for "Copy technical details"
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Environment:
    """Everything the checks read from the computer, replaceable in tests."""

    which: Callable[[str], str | None] = shutil.which
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run
    disk_usage: Callable[[Any], Any] = shutil.disk_usage
    access: Callable[[Any, int], bool] = os.access
    root: Path = Path("/")  # prefix for /dev, /sys and /proc
    user: str = field(default_factory=lambda: os.environ.get("USER") or "your-user-name")

    def path(self, absolute: str) -> Path:
        return self.root / absolute.lstrip("/")


def _dnf(*packages: str) -> str:
    return "sudo dnf install " + " ".join(dict.fromkeys(packages))


# ---------------------------------------------------------------------- FFmpeg


def check_tools(env: Environment) -> CheckResult:
    """FFmpeg availability, and the other command-line tools the recorder calls."""
    missing = [name for name in SYSTEM_TOOLS if not env.which(name)]
    if not missing:
        return CheckResult("tools", "Required programs", OK, "FFmpeg and the capture tools are installed.")
    packages = [SYSTEM_TOOLS[name] for name in missing]
    return CheckResult(
        "tools",
        "Required programs",
        PROBLEM,
        "Capture needs these programs and cannot find them: " + ", ".join(missing) + ".",
        action=f"Open a terminal and run:  {_dnf(*packages)}",
        details="Not on PATH: " + ", ".join(missing),
        data={"missing": missing},
    )


def parse_ffmpeg_version(text: str) -> tuple[int, ...] | None:
    """``(9, 0, 3)`` from ``ffmpeg version 9.0.3 ...`` or ``n7.1``; None for development builds."""
    match = re.search(r"^ff(?:mpeg|probe) version n?(\d+(?:\.\d+)*)", text, re.M)
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def check_ffmpeg_version(env: Environment) -> CheckResult:
    title = "FFmpeg version"
    path = env.which("ffmpeg")
    if not path:
        return CheckResult("ffmpeg_version", title, PROBLEM, "FFmpeg is not installed.", action=_dnf("ffmpeg-free"))
    try:
        output = env.run([path, "-hide_banner", "-version"], capture_output=True, text=True, timeout=10)
        first = (output.stdout or output.stderr).strip().splitlines()[0]
    except (OSError, subprocess.SubprocessError, IndexError) as error:
        return CheckResult(
            "ffmpeg_version",
            title,
            PROBLEM,
            "FFmpeg is installed but did not start.",
            action=f"Reinstall it:  sudo dnf reinstall {SYSTEM_TOOLS['ffmpeg']}",
            details=str(error),
        )
    version = parse_ffmpeg_version(first)
    wanted = ".".join(map(str, MINIMUM_FFMPEG))
    if version is None:
        return CheckResult(
            "ffmpeg_version",
            title,
            WARNING,
            "This FFmpeg does not report a release number, so its features are checked one by one instead.",
            details=first,
        )
    found = ".".join(map(str, version))
    if version[: len(MINIMUM_FFMPEG)] < MINIMUM_FFMPEG:
        return CheckResult(
            "ffmpeg_version",
            title,
            PROBLEM,
            f"FFmpeg {found} is too old. Capture needs FFmpeg {wanted} or newer to record safely.",
            action="Update the system (sudo dnf upgrade). Fedora 42 and later include a new enough FFmpeg.",
            details=first,
            data={"version": found},
        )
    return CheckResult(
        "ffmpeg_version", title, OK, f"FFmpeg {found} is new enough.", details=first, data={"version": found}
    )


def check_ffmpeg_features(env: Environment, capability_check: Callable[..., None] | None = None) -> CheckResult:
    """The exact FFmpeg features the recorder and its verification depend on."""
    title = "FFmpeg recording features"
    if not env.which("ffmpeg") or not env.which("ffprobe"):
        return CheckResult("ffmpeg_features", title, PROBLEM, "FFmpeg is not installed.", action=_dnf("ffmpeg-free"))
    if capability_check is None:
        from ..engine import preview_check

        capability_check = preview_check.check_capabilities
    assert capability_check is not None
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            capability_check(hardware=True, analysis=True)
    except RuntimeError as error:
        missing = [line.strip() for line in str(error).splitlines()[1:] if line.strip()]
        return CheckResult(
            "ffmpeg_features",
            title,
            PROBLEM,
            "This FFmpeg is missing features that Capture needs for lossless recording and checking "
            f"({len(missing) or 'several'} missing).",
            action=(
                "Use Fedora's own FFmpeg package (ffmpeg-free) or the full FFmpeg from RPM Fusion, "
                "then run the setup check again."
            ),
            details=str(error),
            data={"missing": missing},
        )
    except (OSError, subprocess.SubprocessError) as error:
        return CheckResult(
            "ffmpeg_features",
            title,
            PROBLEM,
            "FFmpeg could not be asked what it supports.",
            action=f"Reinstall it:  sudo dnf reinstall {SYSTEM_TOOLS['ffmpeg']}",
            details=str(error),
        )
    return CheckResult(
        "ffmpeg_features",
        title,
        OK,
        "FFmpeg has everything needed for lossless recording (FFV1 video, PCM sound, Matroska) and checking.",
    )


def _registered(env: Environment, option: str) -> set[str]:
    path = env.which("ffmpeg") or "ffmpeg"
    result = env.run([path, "-hide_banner", option], capture_output=True, text=True, timeout=10)
    return {
        name
        for entry in re.findall(r"^\s*[A-Z.|]+\s+(\S+)", (result.stdout or "") + (result.stderr or ""), re.M)
        for name in entry.split(",")
    }


def check_conversion_encoders(env: Environment) -> CheckResult:
    """Optional: encoders for viewing copies. Recording never depends on these."""
    title = "Viewing-copy formats"
    if not env.which("ffmpeg"):
        return CheckResult("encoders", title, PENDING, "Checked once FFmpeg is installed.")
    try:
        encoders = _registered(env, "-encoders")
        filters = _registered(env, "-filters")
    except (OSError, subprocess.SubprocessError) as error:
        return CheckResult("encoders", title, WARNING, "FFmpeg could not list its formats.", details=str(error))
    video = [name for name, _ in VIEWING_ENCODERS if name in encoders]
    audio = [name for name, _ in AUDIO_ENCODERS if name in encoders]
    missing_filters = [name for name in CONVERSION_FILTERS if name not in filters]
    absent = [f"{name} ({purpose})" for name, purpose in (*VIEWING_ENCODERS, *AUDIO_ENCODERS) if name not in encoders]
    data = {"video": video, "audio": audio, "missing_filters": missing_filters}
    details = "Not available: " + (", ".join(absent + missing_filters) or "nothing")
    swap = (
        "Fedora's own FFmpeg (ffmpeg-free) leaves out the x264 and x265 encoders. To add them, enable "
        "RPM Fusion and run:  sudo dnf install libavcodec-freeworld  "
        "This adds the encoders beside the FFmpeg you already have and replaces nothing."
    )
    software = [name for name in video if name != "hevc_nvenc"]
    compatible = [name for name in software if name in ("libx264", "libx265")]
    if "libx264" in video and "libopenh264" not in encoders:
        details = details.replace("libopenh264 (H.264 viewing copies where x264 is missing), ", "")
    if not compatible and "libopenh264" in video and audio and not missing_filters:
        return CheckResult(
            "encoders",
            title,
            OK,
            "H.264 viewing copies, which play almost anywhere, can be made with OpenH264. The files are "
            "larger than x264 would make them, and H.265 is not available.",
            action="Optional. " + swap,
            details=details,
            data=data,
        )
    if not software or not audio or missing_filters:
        summary = (
            "Recording works, but this FFmpeg cannot make H.264, H.265 or AV1 viewing copies."
            if not software
            else "Recording works, but some conversion features are missing from this FFmpeg."
        )
        return CheckResult("encoders", title, WARNING, summary, action=swap, details=details, data=data)
    if not compatible:
        return CheckResult(
            "encoders",
            title,
            WARNING,
            "Recording works, and AV1 viewing copies can be made, but not H.264 or H.265, which most "
            "televisions and older devices need. The Convert tab's recommended H.265 preset is unavailable.",
            action=swap,
            details=details,
            data=data,
        )
    return CheckResult(
        "encoders",
        title,
        OK,
        "Viewing copies can be made with: " + ", ".join(video) + ".",
        details=details,
        data=data,
    )


# ---------------------------------------------------------------------- devices


def discover_video_devices(env: Environment) -> list[dict[str, Any]]:
    """Connected V4L2 capture nodes with their names and stable ``by-id`` paths."""
    by_id = env.path("/dev/v4l/by-id")
    aliases: dict[str, list[str]] = {}
    if by_id.is_dir():
        for link in sorted(by_id.iterdir()):
            with contextlib.suppress(OSError):
                aliases.setdefault(link.resolve().name, []).append(str(link))
    devices = []
    for entry in sorted(env.path("/sys/class/video4linux").glob("video*")):
        try:
            name = (entry / "name").read_text().strip()
        except OSError:
            name = ""
        stable = aliases.get(entry.name, [])
        devices.append(
            {
                "device": str(env.path("/dev") / entry.name),
                "name": name,
                "stable_paths": stable,
                "supported": SUPPORTED_DEVICE.lower() in " ".join([name, *stable]).lower(),
                # index0 is the picture; the USB-Live2's second node carries VBI data only.
                "primary": any(path.endswith("index0") for path in stable) or not stable,
            }
        )
    return devices


def discover_audio_cards(env: Environment) -> list[dict[str, Any]]:
    """Sound cards that can record, from ``/proc/asound``."""
    cards_file = env.path("/proc/asound/cards")
    try:
        text = cards_file.read_text()
    except OSError:
        return []
    cards = []
    for number, identifier, description in re.findall(r"^\s*(\d+)\s+\[(\w+)\s*\]:\s*(.*(?:\n\s{10,}.*)?)", text, re.M):
        description = " ".join(description.split())
        cards.append(
            {
                "card": int(number),
                "id": identifier,
                "description": description,
                "alsa_device": f"hw:CARD={identifier},DEV=0",
                "node": str(env.path(f"/dev/snd/pcmC{number}D0c")),
                "supported": SUPPORTED_DEVICE.lower() in description.lower(),
            }
        )
    return cards


def _permission_action(group: str, env: Environment) -> str:
    return (
        "Unplug the device, plug it back in, then log out and log in again. If it still cannot be opened, "
        f"add your account to the '{group}' group and log in again:  sudo usermod -aG {group} {env.user}"
    )


def check_video_device(env: Environment) -> CheckResult:
    """Hardware discovery and capture-device permissions."""
    title = "Video capture device"
    devices = discover_video_devices(env)
    supported = [device for device in devices if device["supported"] and device["primary"]]
    data = {"devices": devices}
    listing = "\n".join(f"{device['device']}  {device['name']}" for device in devices) or "No V4L2 devices."
    if not supported:
        others = sorted({device["name"] for device in devices if device["name"]})
        extra = f" Other video devices were found ({', '.join(others)}), but they are not supported." if others else ""
        return CheckResult(
            "video_device",
            title,
            PENDING,
            f"No Hauppauge {SUPPORTED_DEVICE} is connected.{extra}",
            action=f"Plug the {SUPPORTED_DEVICE} into a USB port on the computer itself, then check again.",
            details=listing,
            data=data,
        )
    device = supported[0]
    node = Path(device["device"])
    chosen = next((path for path in device["stable_paths"] if path.endswith("index0")), device["device"])
    data["chosen"] = chosen
    if not env.access(node, os.R_OK | os.W_OK):
        return CheckResult(
            "video_device",
            title,
            PROBLEM,
            f"The {SUPPORTED_DEVICE} is connected, but your account is not allowed to use it.",
            action=_permission_action("video", env),
            details=f"No read/write access to {node}\n{listing}",
            data=data,
        )
    return CheckResult(
        "video_device",
        title,
        OK,
        f"The {SUPPORTED_DEVICE} is connected and ready ({device['name'] or node.name}).",
        details=listing,
        data=data,
    )


def check_audio_device(env: Environment) -> CheckResult:
    """The capture device's sound input and its permissions."""
    title = "Audio capture device"
    cards = discover_audio_cards(env)
    supported = [card for card in cards if card["supported"]]
    data = {"cards": cards}
    listing = "\n".join(f"{card['alsa_device']}  {card['description']}" for card in cards) or "No sound cards."
    if not supported:
        return CheckResult(
            "audio_device",
            title,
            PENDING,
            f"The {SUPPORTED_DEVICE}'s sound input is not connected.",
            action=f"Plug in the {SUPPORTED_DEVICE}. Its sound input appears together with its video input.",
            details=listing,
            data=data,
        )
    card = supported[0]
    data["chosen"] = card["alsa_device"]
    if not env.access(Path(card["node"]), os.R_OK | os.W_OK):
        return CheckResult(
            "audio_device",
            title,
            PROBLEM,
            f"The {SUPPORTED_DEVICE}'s sound input is connected, but your account is not allowed to use it.",
            action=_permission_action("audio", env),
            details=f"No read/write access to {card['node']}\n{listing}",
            data=data,
        )
    return CheckResult(
        "audio_device",
        title,
        OK,
        f"The {SUPPORTED_DEVICE}'s sound input is ready ({card['alsa_device']}).",
        details=listing,
        data=data,
    )


# ---------------------------------------------------------------------- storage


def _nearest_existing(folder: Path) -> Path:
    for candidate in (folder, *folder.parents):
        if candidate.exists():
            return candidate
    return Path(folder.anchor or "/")


def check_output_folder(folder: str | os.PathLike[str], env: Environment) -> CheckResult:
    """Can recordings be saved here? Creates nothing that stays behind."""
    title = "Recording folder"
    folder = Path(folder).expanduser()
    existing = _nearest_existing(folder)
    data = {"folder": str(folder)}
    if existing.is_file() or (folder.exists() and not folder.is_dir()):
        return CheckResult(
            "output_folder",
            title,
            PROBLEM,
            f"{existing} is a file, so recordings cannot be saved under it.",
            action="Choose a different recording folder in Settings.",
            data=data,
        )
    try:
        # Prove it by writing: permission bits alone miss read-only and full file systems.
        with tempfile.NamedTemporaryFile(prefix=".capture-setup-check-", dir=existing):
            pass
    except OSError as error:
        return CheckResult(
            "output_folder",
            title,
            PROBLEM,
            f"Capture cannot save into {existing}. The drive may be read-only, full or not yours to write to.",
            action=(
                "Choose a folder you own (for example inside Videos), or reconnect the drive. "
                "An external drive may need to be unlocked or mounted first."
            ),
            details=f"{type(error).__name__}: {error}",
            data=data,
        )
    if existing != folder:
        return CheckResult(
            "output_folder",
            title,
            OK,
            f"{folder} does not exist yet and will be created when the first recording starts.",
            data=data,
        )
    return CheckResult("output_folder", title, OK, f"Recordings can be saved in {folder}.", data=data)


def recording_hours(free_bytes: float) -> float:
    return free_bytes / (MASTER_BYTES_PER_SECOND * ESTIMATE_MARGIN) / 3600


def check_disk_capacity(folder: str | os.PathLike[str], env: Environment) -> CheckResult:
    title = "Free disk space"
    folder = Path(folder).expanduser()
    try:
        free = env.disk_usage(_nearest_existing(folder)).free
    except OSError as error:
        return CheckResult(
            "disk_capacity",
            title,
            PROBLEM,
            f"The free space for {folder} could not be read.",
            action="Check that the drive is connected, or choose a different recording folder in Settings.",
            details=str(error),
        )
    hours = recording_hours(free)
    gib = free / 1024**3
    data = {"free_bytes": free, "recording_hours": round(hours, 2)}
    room = f"{gib:.0f} GiB free, enough for about {hours:.1f} hours of lossless recording"
    if hours < 1:
        return CheckResult(
            "disk_capacity",
            title,
            PROBLEM,
            f"Only {gib:.1f} GiB is free, which is less than one hour of recording.",
            action="Free up space or choose a recording folder on a larger drive. An hour of tape needs about 14 GiB.",
            data=data,
        )
    if hours < FULL_TAPE_HOURS:
        return CheckResult(
            "disk_capacity",
            title,
            WARNING,
            f"{room}. A full four-hour tape needs about 58 GiB.",
            action="Shorter tapes will fit. For long tapes, free up space or use a larger drive.",
            data=data,
        )
    return CheckResult("disk_capacity", title, OK, f"{room}.", data=data)


# ---------------------------------------------------------------------- test recording


def test_recording(
    folder: str | os.PathLike[str],
    env: Environment,
    *,
    video: str | None = None,
    audio: str | None = None,
    video_input: int = 0,
    seconds: int = 10,
    keep: bool = False,
) -> CheckResult:
    """Record a few seconds with the real recorder and let it check its own result.

    With ``video`` and ``audio`` the capture device is used; without them a generated test
    signal is recorded, which proves FFmpeg and the disk but not the hardware. The recording
    goes into a new folder made for it. That folder is removed when the recording passes
    and kept, for the diagnostic report, when it does not.
    """
    hardware = bool(video and audio)
    title = "Test recording" if hardware else "Test recording (generated signal)"
    parent = Path(folder).expanduser()
    try:
        parent.mkdir(parents=True, exist_ok=True)
        workspace = Path(tempfile.mkdtemp(prefix="setup-test-", dir=parent))
    except OSError as error:
        return CheckResult(
            "test_recording",
            title,
            PROBLEM,
            f"A test recording could not be started in {parent}.",
            action="Fix the recording folder first, then try again.",
            details=str(error),
        )
    session = workspace / "session"
    command = [sys.executable, "-m", "capture", "record", "--headless", "--stall-after", "0"]
    command += ["--duration", str(seconds), "--output", str(session)]
    if video and audio:
        command += ["--video", video, "--audio", audio, "--input", str(video_input)]
    else:
        command += ["--synthetic"]
    try:
        run = env.run(command, capture_output=True, text=True, timeout=seconds + 120)
        output = (run.stdout or "") + (run.stderr or "")
        code = run.returncode
    except subprocess.TimeoutExpired as error:
        output, code = f"Timed out after {error.timeout} seconds.", -1
    except OSError as error:
        output, code = str(error), -1
    report: dict[str, Any] = {}
    with contextlib.suppress(OSError, ValueError):
        report = json.loads((session / "report.json").read_text())
    passed = code == 0 and report.get("automatic_checks") == "pass"
    data = {"hardware": hardware, "seconds": seconds, "automatic_checks": report.get("automatic_checks")}
    if passed:
        if keep:
            data["session"] = str(session)
        else:
            shutil.rmtree(workspace, ignore_errors=True)
        what = f"from the {SUPPORTED_DEVICE}" if hardware else "of a generated test signal"
        note = "" if hardware else " This does not test the capture device itself."
        return CheckResult(
            "test_recording",
            title,
            OK,
            f"A {seconds}-second recording {what} was saved, read back and matched exactly.{note}",
            data=data,
        )
    data["session"] = str(session)
    errors = [str(item) for item in report.get("errors", [])]
    return CheckResult(
        "test_recording",
        title,
        PROBLEM,
        "The test recording did not pass its checks." + (f" {errors[0]}" if errors else ""),
        action=(
            "Check that the player is connected and playing, then try again. If it keeps failing, "
            f"export a diagnostic report from the Help menu. The test files were kept in {workspace}."
        ),
        details="\n".join([*errors, output.strip()[-4000:]]),
        data=data,
    )


test_recording.__test__ = False  # type: ignore[attr-defined]  # not a pytest test


# ---------------------------------------------------------------------- running


def run_checks(
    folder: str | os.PathLike[str],
    env: Environment | None = None,
    *,
    with_test_recording: bool = False,
    use_hardware: bool = True,
    progress: Callable[[CheckResult], None] | None = None,
) -> list[CheckResult]:
    """Run every check in the order a person would fix things. Never raises."""
    env = env or Environment()
    checks: list[Callable[[], CheckResult]] = [
        lambda: check_tools(env),
        lambda: check_ffmpeg_version(env),
        lambda: check_ffmpeg_features(env),
        lambda: check_conversion_encoders(env),
        lambda: check_video_device(env),
        lambda: check_audio_device(env),
        lambda: check_output_folder(folder, env),
        lambda: check_disk_capacity(folder, env),
    ]
    results: list[CheckResult] = []

    def add(check: Callable[[], CheckResult]) -> None:
        try:
            result = check()
        except Exception as error:  # a broken check must not stop the others
            result = CheckResult(
                "internal",
                "Setup check",
                WARNING,
                "One check could not be completed.",
                details=f"{type(error).__name__}: {error}",
            )
        results.append(result)
        if progress:
            progress(result)

    for check in checks:
        add(check)
    if with_test_recording:
        by_id = {result.id: result for result in results}
        blocked = [
            by_id[name].title for name in ("tools", "ffmpeg_features", "output_folder") if by_id[name].status == PROBLEM
        ]
        video, audio = by_id["video_device"], by_id["audio_device"]
        if blocked:
            add(
                lambda: CheckResult(
                    "test_recording",
                    "Test recording",
                    PENDING,
                    "Not run yet, because these need fixing first: " + ", ".join(blocked) + ".",
                )
            )
        elif use_hardware and video.status == OK and audio.status == OK:
            add(lambda: test_recording(folder, env, video=video.data["chosen"], audio=audio.data["chosen"]))
        else:
            add(lambda: test_recording(folder, env))
    return results


def overall(results: list[CheckResult]) -> str:
    """The worst status present."""
    return max((result.status for result in results), key=_ORDER.__getitem__, default=OK)


def ready_to_record(results: list[CheckResult]) -> bool:
    """True when nothing is a problem and the capture device is present."""
    by_id = {result.id: result for result in results}
    return overall(results) != PROBLEM and all(
        by_id.get(name) is not None and by_id[name].status == OK for name in ("video_device", "audio_device")
    )


_MARKS = {OK: "OK      ", WARNING: "WARNING ", PROBLEM: "PROBLEM ", PENDING: "PENDING "}


def format_text(results: list[CheckResult], *, technical: bool = False) -> str:
    lines = []
    for result in results:
        lines.append(f"{_MARKS[result.status]}{result.title}: {result.summary}")
        if result.action and result.status != OK:
            lines.append(f"          What to do: {result.action}")
        if technical and result.details:
            lines.extend(f"          | {line}" for line in result.details.splitlines())
    status = overall(results)
    if status == PROBLEM:
        lines.append("\nCapture is not ready to record. Fix the items marked PROBLEM, then run this check again.")
    elif not ready_to_record(results):
        lines.append("\nThe software is ready. Connect the capture device to finish the check.")
    elif status == WARNING:
        lines.append("\nCapture is ready to record. The warnings above are optional.")
    else:
        lines.append("\nCapture is ready to record.")
    return "\n".join(lines) + "\n"
