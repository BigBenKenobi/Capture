"""Checks that need the real USB-Live2. Reported as pending everywhere else."""

from argparse import Namespace
from pathlib import Path

import pytest

from capture.engine import hardware_capture as hardware

pytestmark = pytest.mark.hardware


def find_usb_live2():
    video = next((str(path) for path in sorted(Path("/dev/v4l/by-id").glob("*USB-Live2*video-index0"))), None)
    cards = Path("/proc/asound/cards")
    audio = None
    if cards.exists():
        import re

        match = re.search(r"^\s*\d+\s+\[(\w+)\s*\]:.*\n.*USB-Live2", cards.read_text(), re.M)
        if match:
            audio = f"hw:CARD={match.group(1)},DEV=0"
    return video, audio


def test_usb_live2_is_discovered():
    video, audio = find_usb_live2()
    assert video, "No USB-Live2 video device under /dev/v4l/by-id"
    assert audio, "No USB-Live2 ALSA capture card in /proc/asound/cards"


def test_usb_live2_passes_capture_preflight():
    video, audio = find_usb_live2()
    args = Namespace(synthetic=False, video=video, audio=audio)
    devices = hardware.preflight(args)
    assert "PAL" in devices["--list-standards"]
    assert "YUYV" in devices["--list-formats-ext"]
