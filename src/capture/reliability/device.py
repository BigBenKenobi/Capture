"""Capture device presence, identity and what to do when it disappears.

Nothing here is specific to the USB-Live2: devices are found through the
generic V4L2 and ALSA entries in ``/sys`` and ``/proc``, so other V4L2 hardware
can be added later without changing this module.

The exact text FFmpeg logs when a USB capture device is unplugged has not been
confirmed on the hardware yet; the patterns below cover the kernel's standard
error strings and stay marked as pending hardware verification in the docs.
"""

import re
import stat
from pathlib import Path

from ._io import read_json, utc_now, write_json_atomic
from .disk import classify_write_error, new_session_folder

_INPUT_LINE = re.compile(r"video4linux2|v4l2|alsa|VIDIOC_|demux|\bin#\d|Error (during|while) reading", re.I)
_GONE = re.compile(r"No such device|Input/output error", re.I)


def classify_capture_failure(log_text):
    """Explain why FFmpeg stopped, from its log. Returns a list of ``{"kind", "message"}``.

    Kinds: ``device_disconnected``, ``disk_full``, ``read_only``, ``storage_disconnected``.
    An empty list means the log does not show a recognised cause.
    """
    causes = {}
    for line in str(log_text).splitlines():
        if _INPUT_LINE.search(line) and _GONE.search(line):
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


PART_FILE = "part.json"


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
