"""Capture device presence, identity and what to do when it disappears.

Nothing here is specific to the USB-Live2: devices are found through the
generic V4L2 and ALSA entries in ``/sys`` and ``/proc``, so other V4L2 hardware
can be added later without changing this module.

The text FFmpeg logs when the USB-Live2 is unplugged was confirmed on the hardware on
2026-12-22: ``ioctl(VIDIOC_DQBUF): No such device``, an ALSA xrun, then ``ALSA read error:
No such device``. Other devices may word it differently; the patterns below cover the
kernel's standard error strings.
"""

import re
import stat
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ._io import read_json, utc_now, write_json_atomic
from .disk import classify_write_error, new_session_folder

_INPUT_LINE = re.compile(r"video4linux2|v4l2|alsa|VIDIOC_|demux|\bin#\d|Error (during|while) reading", re.I)
_GONE = re.compile(r"No such device|Input/output error", re.I)


def is_disconnection_line(line):
    """True for an FFmpeg log line that says the capture device itself went away."""
    return bool(_INPUT_LINE.search(line) and _GONE.search(line))


def classify_capture_failure(log_text):
    """Explain why FFmpeg stopped, from its log. Returns a list of ``{"kind", "message"}``.

    Kinds: ``device_disconnected``, ``disk_full``, ``read_only``, ``storage_disconnected``.
    An empty list means the log does not show a recognised cause.
    """
    causes = {}
    for line in str(log_text).splitlines():
        if is_disconnection_line(line):
            causes.setdefault("device_disconnected", "The capture device stopped responding or was unplugged.")
            continue
        storage = classify_write_error(line)
        if storage:
            causes.setdefault(*storage)
    return [{"kind": kind, "message": message} for kind, message in causes.items()]


def video_device_present(path):
    try:
        return stat.S_ISCHR(Path(path).stat().st_mode)
    except OSError:
        return False


def alsa_card_present(audio, cards_file="/proc/asound/cards"):
    """``audio`` is the recorder's ALSA name, e.g. ``hw:CARD=Audio,DEV=0`` or ``hw:2,0``."""
    match = re.match(r"(?:plug)?hw:(?:CARD=)?([^,]+)", audio or "")
    if not match:
        return False
    card = match.group(1)
    try:
        text = Path(cards_file).read_text()
    except OSError:
        return False
    if card.isdigit():
        return bool(re.search(rf"^\s*{card}\s+\[", text, re.M))
    return bool(re.search(rf"\[{re.escape(card)}\s*\]", text))


class DevicePresence:
    """Poll whether the selected video and audio devices still exist. Cheap: two stat-sized reads."""

    def __init__(self, video, audio, cards_file="/proc/asound/cards"):
        self.video, self.audio, self.cards_file = video, audio, cards_file

    def status(self):
        video = video_device_present(self.video)
        audio = alsa_card_present(self.audio, self.cards_file)
        return {"video": video, "audio": audio, "connected": video and audio}


def hardware_identity(video_device, sys_root="/sys"):
    """Identify the hardware behind a V4L2 node in a way that survives re-plugging.

    Returns USB vendor/product ids, serial number when the device has one, the USB
    port path and the kernel driver. ``/dev/videoN`` numbers change; these do not.
    """
    node = Path(video_device)
    try:
        name = node.resolve().name
        device = (Path(sys_root) / "class" / "video4linux" / name / "device").resolve(strict=True)
    except OSError:
        return None

    def read(folder, attribute):
        try:
            return (folder / attribute).read_text().strip() or None
        except OSError:
            return None

    identity = {"v4l2_name": read(Path(sys_root) / "class" / "video4linux" / name, "name")}
    try:
        identity["driver"] = (device / "driver").resolve(strict=True).name
    except OSError:
        identity["driver"] = None
    folder = device
    while folder != folder.parent:
        if (folder / "idVendor").exists():
            identity.update(
                vendor_id=read(folder, "idVendor"),
                product_id=read(folder, "idProduct"),
                serial=read(folder, "serial"),
                manufacturer=read(folder, "manufacturer"),
                product=read(folder, "product"),
                usb_port=folder.name,
            )
            break
        folder = folder.parent
    else:
        return identity
    identity["stable_id"] = ":".join(
        filter(
            None,
            (
                "usb",
                identity["vendor_id"],
                identity["product_id"],
                identity["serial"] or f"port-{identity['usb_port']}",
            ),
        )
    )
    return identity


def _usb_device_folder(start):
    """The USB device folder (the one with ``idVendor``) at or above ``start``, or ``None``."""
    folder = start
    while folder != folder.parent:
        if (folder / "idVendor").exists():
            return folder
        folder = folder.parent
    return None


@dataclass
class CaptureDevice:
    """One capture device the operator can pick: a V4L2 video node and, when found, its ALSA card."""

    label: str
    video: str  # stable path when there is one (/dev/v4l/by-id/...), else /dev/videoN
    audio: str | None  # hw:CARD=<id>,DEV=0, or None when no matching sound card was found
    identity: dict = field(default_factory=dict)
    audio_matched_by: str | None = None  # "usb" (same USB device) | "name" | None

    @property
    def stable_id(self):
        return self.identity.get("stable_id")

    def as_dict(self):
        return asdict(self)


def _sound_cards(sys_root, cards_file):
    """``[(card id, description, usb device folder or None)]`` for every ALSA card."""
    try:
        text = Path(cards_file).read_text()
    except OSError:
        return []
    cards = []
    for number, card_id, description in re.findall(r"^\s*(\d+)\s+\[(\S+)\s*\]:\s*(.*)$", text, re.M):
        usb = None
        try:
            usb = _usb_device_folder(
                (Path(sys_root) / "class" / "sound" / f"card{number}" / "device").resolve(strict=True)
            )
        except OSError:
            pass
        cards.append((card_id, description, usb))
    return cards


def list_capture_devices(dev_root="/dev", sys_root="/sys", cards_file="/proc/asound/cards"):
    """Every V4L2 capture device with its matching sound card, most stable name first.

    A video node is paired with the sound card on the same USB device. When that
    cannot be read, a card whose description shares the product name is used and
    the match is marked as by name. Metadata-only nodes (``index1`` and up) are
    left out. Nothing is opened, so listing never disturbs a running capture.
    """
    dev_root = Path(dev_root)
    nodes = {}
    for link in sorted((dev_root / "v4l" / "by-id").glob("*-video-index0")):
        try:
            nodes.setdefault(link.resolve(strict=True).name, str(link))
        except OSError:
            continue
    for node in sorted(dev_root.glob("video[0-9]*"), key=lambda path: int(path.name[5:])):
        index = Path(sys_root) / "class" / "video4linux" / node.name / "index"
        try:
            first = index.read_text().strip() == "0"
        except OSError:
            first = True
        if first:
            nodes.setdefault(node.name, str(node))
    cards = _sound_cards(sys_root, cards_file)
    devices = []
    for name, path in nodes.items():
        identity = hardware_identity(dev_root / name, sys_root) or {}
        label = identity.get("product") or identity.get("v4l2_name") or name
        audio = matched = None
        try:
            usb = _usb_device_folder((Path(sys_root) / "class" / "video4linux" / name / "device").resolve(strict=True))
        except OSError:
            usb = None
        for card_id, _description, card_usb in cards:
            if usb is not None and card_usb == usb:
                audio, matched = f"hw:CARD={card_id},DEV=0", "usb"
                break
        if audio is None:
            words = [word for word in re.findall(r"[A-Za-z0-9]{4,}", label) if word.lower() not in ("video", "capture")]
            for card_id, description, _ in cards:
                if any(word.lower() in description.lower() or word.lower() in card_id.lower() for word in words):
                    audio, matched = f"hw:CARD={card_id},DEV=0", "name"
                    break
        devices.append(CaptureDevice(label, path, audio, identity, matched))
    return devices


def find_device(devices, stable_id=None, video=None):
    """The remembered device among ``devices``: by hardware identity first, then by path."""
    for device in devices:
        if stable_id and device.stable_id == stable_id:
            return device
    for device in devices:
        if video and device.video == video:
            return device
    return None


def device_test_command(device, seconds=3, channel=0, ffmpeg="ffmpeg"):
    """A short read from the device that writes no file (output goes to FFmpeg's null muxer)."""
    command = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "info", "-nostats",
               "-f", "v4l2", "-standard", "PAL", "-channel", str(channel), "-input_format", "yuyv422",
               "-video_size", "720x576", "-i", device.video]  # fmt: skip
    if device.audio:
        command += ["-f", "alsa", "-sample_rate", "48000", "-ch_layout", "stereo", "-i", device.audio]
    return [*command, "-t", str(seconds), "-progress", "pipe:1", "-f", "null", "-"]


def explain_start_failure(log_text):
    """Say in plain words why a recording never began, from FFmpeg's log. Always returns a sentence."""
    log_text = str(log_text)
    if re.search(r"Device or resource busy", log_text, re.I):
        return "The capture device is in use by another program. Close it and press Record again."
    if re.search(r"Permission denied", log_text, re.I):
        return (
            "This user is not allowed to use the capture device or the recordings folder. "
            "For the device, add the user to the 'video' and 'audio' groups."
        )
    for cause in classify_capture_failure(log_text):
        return cause["message"]
    if re.search(r"No such (file or directory|device)|Cannot open (video|audio) device", log_text, re.I):
        return "The capture device was not found. Check that it is plugged in, then press Record again."
    return "The capture program could not begin. Copy the technical details below if this keeps happening."


def check_device(device, seconds=3, channel=0, ffmpeg="ffmpeg", run=subprocess.run):
    """Check that the device delivers picture (and sound) right now, without recording anything.

    Returns ``{"ok", "frames", "audio_seconds", "problems": [...], "log_tail"}``. It
    proves the device can be opened with the recorder's settings and that frames
    arrive; it says nothing about picture quality or about a tape.
    """
    result = {"ok": False, "frames": 0, "audio_seconds": None, "problems": [], "log_tail": ""}
    if not video_device_present(device.video):
        result["problems"].append("The video device is not connected.")
        return result
    if not device.audio:
        result["problems"].append("No sound card was found for this device, so recordings would have no sound.")
    try:
        finished = run(
            device_test_command(device, seconds, channel, ffmpeg), capture_output=True, text=True, errors="replace",
            timeout=seconds + 20, stdin=subprocess.DEVNULL,
        )  # fmt: skip
    except FileNotFoundError:
        result["problems"].append("FFmpeg is not installed.")
        return result
    except subprocess.TimeoutExpired:
        result["problems"].append("The device did not answer in time. Unplug it, plug it back in and try again.")
        return result
    frames = [int(value) for value in re.findall(r"^frame=\s*(\d+)", finished.stdout, re.M)]
    result["frames"] = frames[-1] if frames else 0
    result["log_tail"] = "\n".join(finished.stderr.splitlines()[-12:])
    log_text = finished.stderr
    if re.search(r"Device or resource busy", log_text, re.I):
        result["problems"].append("The device is in use by another program (or by a recording).")
    elif re.search(r"Permission denied", log_text, re.I):
        result["problems"].append(
            "This user is not allowed to use the device. Add the user to the 'video' and 'audio' groups."
        )
    for cause in classify_capture_failure(log_text):
        if cause["kind"] == "device_disconnected":
            result["problems"].append(cause["message"])
    if finished.returncode != 0 and not result["problems"]:
        result["problems"].append(f"FFmpeg could not read from the device (exit status {finished.returncode}).")
    expected = seconds * 25
    if finished.returncode == 0 and result["frames"] < expected * 0.8:
        result["problems"].append(
            f"Only {result['frames']} of about {expected} expected pictures arrived in {seconds} s."
        )
    result["ok"] = finished.returncode == 0 and result["frames"] >= expected * 0.8 and bool(device.audio)
    return result


PART_FILE = "part.json"


def tape_parts(session):
    """``(first session folder, [part folder names])`` for the tape a session belongs to.

    A session that was never continued is its own single part.
    """
    session = Path(session)
    own, _ = read_json(session / PART_FILE)
    own = own if isinstance(own, dict) else {}
    first = session.parent / own["tape_session"] if own.get("tape_session") else session
    index, _ = read_json(first / PART_FILE)
    index = index if isinstance(index, dict) else {}
    parts = [part for part in index.get("parts", []) if isinstance(part, str)] or [first.name]
    return first, parts


def is_last_part(session):
    """Whether nothing has been recorded after this session as a later part of the same tape."""
    _, parts = tape_parts(session)
    return parts[-1] == Path(session).name


def continuation_folder(session, reason):
    """Create the folder for the next part of an interrupted tape and link the two.

    ``Tape 12`` continues as ``Tape 12 part 2``. The original session is only
    given a small ``part.json`` naming its parts; none of its recordings change.
    """
    session = Path(session)
    own, _ = read_json(session / PART_FILE)
    own = own if isinstance(own, dict) else {}
    first = session.parent / own["tape_session"] if own.get("tape_session") else session
    index, _ = read_json(first / PART_FILE)
    index = index if isinstance(index, dict) else {}
    parts = [part for part in index.get("parts", []) if isinstance(part, str)] or [first.name]
    number = len(parts) + 1
    folder = new_session_folder(first.parent, f"{first.name} part {number}")
    parts.append(folder.name)
    link = {"schema": "capture.recording-part", "schema_version": 1, "tape_session": first.name}
    write_json_atomic(
        folder / PART_FILE, {**link, "part": number, "continues": session.name, "reason": reason, "created": utc_now()}
    )
    write_json_atomic(first / PART_FILE, {**link, "part": 1, "parts": parts})
    return folder
