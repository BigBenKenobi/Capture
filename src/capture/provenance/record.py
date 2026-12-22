"""Capture provenance: what was used to make a recording, kept in ``provenance.json``.

The record holds enough to reproduce or investigate a capture: application,
FFmpeg and operating system versions, the capture device and its driver, the
inputs and signal settings, the exact command, start and end times, warnings,
verification results and the calibration profile in use.

Nothing here is guessed. A value that cannot be established is stored as
``null``. Records rebuilt for sessions captured before this module existed are
marked ``"origin": "reconstructed"``, and only hold what those sessions saved.
"""

import json
import os
import platform
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path

PROVENANCE_NAME = "provenance.json"
SCHEMA_VERSION = 1
# Nominal frame rates of the analogue standards; the device does not let FFmpeg choose.
STANDARD_FRAME_RATES = {"PAL": "25", "SECAM": "25", "NTSC": "30000/1001"}


def _iso(moment):
    """ISO 8601 UTC from a datetime or epoch seconds; ``None`` stays ``None``."""
    if moment is None:
        return None
    if not isinstance(moment, datetime):
        moment = datetime.fromtimestamp(float(moment), UTC)
    return moment.astimezone(UTC).isoformat(timespec="milliseconds")


def _read(path):
    try:
        return Path(path).read_text(errors="replace").strip()
    except OSError:
        return None


def _version(distribution):
    try:
        return metadata.version(distribution)
    except metadata.PackageNotFoundError:
        return None


def application_info():
    from capture import __version__

    return {
        "name": "Capture",
        "version": __version__,
        "python": platform.python_version(),
        "executable": sys.executable,
        "dependencies": {"PySide6": _version("PySide6")},
    }


def ffmpeg_info(executable="ffmpeg"):
    """Version, build configuration and library versions of the FFmpeg that will record."""
    info = {
        "executable": shutil.which(executable),
        "version": None,
        "configuration": None,
        "libraries": {},
        "banner": None,
    }
    try:
        run = subprocess.run(
            [executable, "-hide_banner", "-version"], capture_output=True, text=True, timeout=10, check=True
        )
    except (OSError, subprocess.SubprocessError) as error:
        info["error"] = str(error)
        return info
    lines = run.stdout.splitlines()
    info["banner"] = lines[0] if lines else None
    for line in lines:
        if match := re.match(r"ffmpeg version (\S+)", line):
            info["version"] = match.group(1)
        elif line.startswith("configuration:"):
            info["configuration"] = line.partition(":")[2].strip()
        elif match := re.match(r"(lib\w+)\s+([\d. ]+)/", line):
            info["libraries"][match.group(1)] = match.group(2).replace(" ", "")
    return info


def os_info():
    try:
        release = platform.freedesktop_os_release()
    except OSError:
        release = {}
    return {
        "system": platform.system(),
        "kernel": platform.release(),
        "kernel_build": platform.version(),
        "machine": platform.machine(),
        "distribution": release.get("NAME"),
        "distribution_version": release.get("VERSION_ID"),
        "description": release.get("PRETTY_NAME"),
    }


def _usb_identity(device):
    """Walk up sysfs from a device to the USB device that owns it."""
    for node in (device, *device.parents):
        if (node / "idVendor").is_file():
            return {
                key: _read(node / name)
                for key, name in (
                    ("vendor_id", "idVendor"),
                    ("product_id", "idProduct"),
                    ("revision", "bcdDevice"),
                    ("manufacturer", "manufacturer"),
                    ("product", "product"),
                    ("serial", "serial"),
                    ("bus", "busnum"),
                    ("port", "devpath"),
                    ("speed_mbps", "speed"),
                )
            }
    return None


def _driver(device, sysfs):
    for node in (device, *device.parents):
        link = node / "driver"
        if link.exists():
            name = link.resolve().name
            return {
                "name": name,
                "module_version": _read(sysfs / "module" / name / "version"),
                "kernel": platform.release(),
            }
        if node == sysfs:
            break
    return None


def video_device_info(device, sysfs="/sys", dev="/dev", v4l2_ctl="v4l2-ctl"):
    """Stable identifiers, USB identity and driver of a V4L2 capture device."""
    sysfs, dev = Path(sysfs), Path(dev)
    info = {
        "path": str(device),
        "node": None,
        "name": None,
        "stable_paths": [],
        "usb": None,
        "driver": None,
        "v4l2": None,
    }
    if not device:
        return info
    node = Path(os.path.realpath(device))
    info["node"] = str(node)
    entry = sysfs / "class" / "video4linux" / node.name
    info["name"] = _read(entry / "name")
    if (entry / "device").exists():
        hardware = (entry / "device").resolve()
        info["usb"], info["driver"] = _usb_identity(hardware), _driver(hardware, sysfs.resolve())
    for directory in ("by-id", "by-path"):
        for link in sorted((dev / "v4l" / directory).glob("*")):
            if os.path.realpath(link) == str(node):
                info["stable_paths"].append(str(link))
    if v4l2_ctl and shutil.which(v4l2_ctl):
        try:
            run = subprocess.run(
                [v4l2_ctl, "--device", str(device), "--all"], capture_output=True, text=True, timeout=10, check=False
            )
            info["v4l2"] = parse_v4l2_all(run.stdout + run.stderr)
        except (OSError, subprocess.SubprocessError):
            pass
    return info


def parse_v4l2_all(text):
    """The identifying lines of ``v4l2-ctl --all``."""
    fields = {
        "driver": r"Driver name\s*:\s*(.+)",
        "card": r"Card type\s*:\s*(.+)",
        "bus": r"Bus info\s*:\s*(.+)",
        "driver_version": r"Driver version\s*:\s*(.+)",
        "input": r"Video input\s*:\s*(.+)",
        "standard": r"Video Standard\s*=\s*(.+)",
    }
    return {
        key: (match.group(1).strip() if (match := re.search(pattern, text or "")) else None)
        for key, pattern in fields.items()
    }


def audio_device_info(device, proc="/proc"):
    """ALSA card identity for a ``hw:CARD=name,DEV=n`` (or ``hw:n,m``) device."""
    proc = Path(proc)
    info = {"device": device, "card": None, "card_number": None, "name": None, "usb_id": None, "pcm_device": None}
    match = re.match(r"(?:plug)?hw:(?:CARD=)?([^,]+)(?:,(?:DEV=)?(\d+))?", device or "")
    if not match:
        return info
    info["card"], info["pcm_device"] = match.group(1), int(match.group(2) or 0)
    card = proc / "asound" / (f"card{info['card']}" if info["card"].isdigit() else info["card"])
    if card.exists():
        resolved = card.resolve()
        if number := re.fullmatch(r"card(\d+)", resolved.name):
            info["card_number"] = int(number.group(1))
        info["usb_id"] = _read(resolved / "usbid")
        info["name"] = _read(resolved / "id")
    for line in (_read(proc / "asound" / "cards") or "").splitlines():
        if (found := re.match(r"\s*(\d+)\s+\[(\S+)\s*\]:\s*(.+)", line)) and (
            found.group(2) == info["card"] or int(found.group(1)) == info["card_number"]
        ):
            info["card_number"], info["name"] = int(found.group(1)), found.group(3).strip()
    return info


def _option(command, name, after=0):
    for index in range(after, len(command) - 1):
        if command[index] == name:
            return command[index + 1]
    return None


def settings_from_command(command):
    """Read the signal settings out of a capture command line, without assuming any."""
    command = [str(part) for part in command or []]
    standard = _option(command, "-standard")
    channel, rate, channels = _option(command, "-channel"), _option(command, "-ar"), _option(command, "-ac")
    device_rate = _option(command, "-sample_rate")
    return {
        "video_standard": standard,
        "video_input": int(channel) if channel and channel.isdigit() else None,
        "resolution": _option(command, "-video_size"),
        "frame_rate": _option(command, "-framerate") or STANDARD_FRAME_RATES.get(standard),
        "pixel_format": {"device": _option(command, "-input_format"), "master": _option(command, "-pix_fmt")},
        "audio_sample_rate": {
            "device": int(device_rate) if device_rate else None,
            "master": int(rate) if rate else None,
        },
        "audio_channels": int(channels) if channels else None,
        "video_codec": _option(command, "-c:v"),
        "audio_codec": _option(command, "-c:a"),
    }


def begin_provenance(
    command,
    *,
    video_device=None,
    audio_device=None,
    video_input=None,
    settings=None,
    calibration_profile=None,
    started_at=None,
    synthetic=False,
    ffmpeg="ffmpeg",
    extra_settings=None,
):
    """Build the record at the start of a capture.

    ``settings`` overrides or completes what is read from ``command``;
    ``extra_settings`` holds any other relevant options (field order, timers).
    ``calibration_profile`` is the profile's identifier or a small descriptive mapping.
    """
    signal = settings_from_command(command)
    signal.update(settings or {})
    if video_input is not None:
        signal["video_input"] = video_input
    signal["audio_input"] = audio_device
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "capture-provenance",
        "origin": "recorded",
        "application": application_info(),
        "ffmpeg": ffmpeg_info(ffmpeg),
        "operating_system": os_info(),
        "capture_device": {
            "synthetic": bool(synthetic),
            "video": None if synthetic else video_device_info(video_device),
            "audio": None if synthetic else audio_device_info(audio_device),
        },
        "settings": signal,
        "extra_settings": dict(extra_settings or {}),
        "command": [str(part) for part in command],
        "started_at": _iso(started_at if started_at is not None else datetime.now(UTC)),
        "ended_at": None,
        "warnings": [],
        "verification": None,
        "calibration_profile": calibration_profile,
    }


def finish_provenance(record, *, ended_at=None, warnings=(), verification=None):
    """Return the record completed with the end time, warnings and verification results."""
    return {
        **record,
        "ended_at": _iso(ended_at if ended_at is not None else datetime.now(UTC)),
        "warnings": [*record.get("warnings", []), *(str(w) for w in warnings)],
        "verification": verification if verification is not None else record.get("verification"),
    }


def write_provenance(session, record):
    """Write ``provenance.json`` in one step; a crash leaves the old or the new file."""
    path = Path(session) / PROVENANCE_NAME
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(json.dumps(record, indent=2, default=str) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return path


def _load(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def read_provenance(session):
    """The stored record, or ``None`` when missing or damaged."""
    record = _load(Path(session) / PROVENANCE_NAME)
    return record if record and record.get("kind") == "capture-provenance" else None


def verification_summary(report):
    """The capture audit's outcome from a session ``report.json`` mapping."""
    if not report:
        return None
    return {
        "automatic_checks": report.get("automatic_checks"),
        "errors": list(report.get("errors", [])),
        "clean_exit": report.get("clean_exit"),
        "duration_completed": report.get("duration_completed"),
        "hardware_verified": report.get("hardware_verified"),
    }


def reconstruct_provenance(session):
    """Rebuild what can be known for a session recorded before provenance existed.

    Uses only that session's own ``session.json``, ``report.json`` and
    ``master-metadata.json``. FFmpeg, operating system and application versions
    were not saved by those sessions and stay ``null``; today's versions are
    never substituted. Returns ``None`` when there is no ``session.json``.
    """
    session = Path(session)
    saved = _load(session / "session.json")
    if saved is None:
        return None
    report = _load(session / "report.json") or {}
    arguments = saved.get("arguments") or {}
    command = [str(part) for part in saved.get("command") or []]
    devices = saved.get("devices") or {}
    synthetic = bool(saved.get("synthetic"))
    origin = saved.get("wallclock_origin")
    seconds = report.get("elapsed_seconds", report.get("capture_seconds"))
    settings = settings_from_command(command)
    if arguments.get("input") is not None and not synthetic:
        settings["video_input"] = arguments["input"]
    settings["audio_input"] = arguments.get("audio")
    video = None
    if not synthetic:
        listed = next(
            (
                item
                for item in devices.get("video", [])
                if arguments.get("video") in (item.get("device"), *item.get("stable_paths", []))
            ),
            {},
        )
        video = {
            "path": arguments.get("video"),
            "node": listed.get("device"),
            "name": listed.get("name"),
            "stable_paths": listed.get("stable_paths", []),
            "usb": None,
            "driver": None,
            "v4l2": parse_v4l2_all(devices["--all"]) if devices.get("--all") else None,
        }
    metadata_file = _load(session / "master-metadata.json") or {}
    streams = [
        {
            key: stream.get(key)
            for key in (
                "codec_type",
                "codec_name",
                "width",
                "height",
                "pix_fmt",
                "field_order",
                "r_frame_rate",
                "sample_rate",
                "channels",
                "sample_fmt",
            )
            if stream.get(key) is not None
        }
        for stream in metadata_file.get("streams", [])
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "capture-provenance",
        "origin": "reconstructed",
        "reconstructed_at": _iso(datetime.now(UTC)),
        "application": {"name": "Capture", "version": None, "python": None, "executable": None, "dependencies": {}},
        "ffmpeg": {"executable": None, "version": None, "configuration": None, "libraries": {}, "banner": None},
        "operating_system": None,
        "capture_device": {
            "synthetic": synthetic,
            "video": video,
            "audio": None
            if synthetic
            else {"device": arguments.get("audio"), "alsa_cards": devices.get("alsa_cards") or None},
        },
        "settings": settings,
        "extra_settings": {
            key: value
            for key, value in arguments.items()
            if key in ("field_order", "duration", "stall_after", "stall_every", "meter")
        },
        "command": command,
        "started_at": _iso(origin),
        "ended_at": _iso(origin + seconds) if origin is not None and seconds is not None else None,
        "warnings": [str(w) for w in report.get("capture_warnings", [])],
        "verification": verification_summary(report) if report else None,
        "calibration_profile": None,
        "master_streams": streams or None,
    }
