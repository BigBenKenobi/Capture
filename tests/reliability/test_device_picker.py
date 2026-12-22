"""Listing capture devices, pairing picture with sound, and the no-file device test.

Everything here uses a made-up /dev, /sys and a stand-in FFmpeg, so it proves the logic and
never a real USB-Live2. Hardware confirmation is listed as pending in docs/reliability.md.
"""

import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from capture.reliability import device

CARDS = (
    " 0 [PCH            ]: HDA-Intel - HDA Intel PCH\n"
    "                      HDA Intel PCH at 0xf7f10000 irq 33\n"
    " 2 [Audio          ]: USB-Audio - HCW USB-Live2 Audio\n"
    " 3 [Grabber        ]: USB-Audio - Other Grabber\n"
)


class Machine:
    """A small fake of the parts of /dev, /sys and /proc that device listing reads."""

    def __init__(self, folder):
        self.root = Path(folder)
        self.dev, self.sys, self.cards = self.root / "dev", self.root / "sys", self.root / "cards"
        (self.dev / "v4l/by-id").mkdir(parents=True)
        (self.sys / "class/video4linux").mkdir(parents=True)
        (self.sys / "class/sound").mkdir(parents=True)
        self.cards.write_text(CARDS)

    def usb(self, port, vendor, product_id, product, serial=None):
        folder = self.sys / "devices/usb1" / port
        folder.mkdir(parents=True)
        for name, value in (("idVendor", vendor), ("idProduct", product_id), ("product", product), ("serial", serial)):
            if value:
                (folder / name).write_text(value + "\n")
        return folder

    def video(self, usb, number, index=0, by_id=None):
        interface = usb / f"{usb.name}:1.0"
        node = interface / f"video4linux/video{number}"
        node.mkdir(parents=True)
        (node / "device").symlink_to(interface)
        (node / "index").write_text(f"{index}\n")
        (node / "name").write_text("Video Capture\n")
        (self.sys / f"class/video4linux/video{number}").symlink_to(node)
        (self.dev / f"video{number}").write_text("")
        if by_id:
            (self.dev / "v4l/by-id" / by_id).symlink_to(self.dev / f"video{number}")

    def sound(self, usb, number):
        interface = usb / f"{usb.name}:1.1"
        interface.mkdir(parents=True, exist_ok=True)
        card = self.sys / f"class/sound/card{number}"
        card.mkdir()
        (card / "device").symlink_to(interface)

    def devices(self):
        return device.list_capture_devices(self.dev, self.sys, self.cards)


class Listing(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.machine = Machine(folder.name)

    def test_picture_is_paired_with_the_sound_card_on_the_same_usb_device(self):
        machine = self.machine
        live2 = machine.usb("1-4", "2040", "c220", "USB Live 2", "0013567890")
        machine.video(live2, 3, by_id="usb-Hauppauge_USB-Live2-video-index0")
        machine.video(live2, 4, index=1)  # metadata node: never offered
        machine.sound(live2, 2)
        other = machine.usb("1-6", "1b71", "3002", "Other Grabber")
        machine.video(other, 0)
        machine.sound(other, 3)
        found = machine.devices()
        self.assertEqual([entry.label for entry in found], ["USB Live 2", "Other Grabber"])
        first, second = found
        self.assertTrue(first.video.endswith("by-id/usb-Hauppauge_USB-Live2-video-index0"))  # the stable path
        self.assertEqual((first.audio, first.audio_matched_by), ("hw:CARD=Audio,DEV=0", "usb"))
        self.assertEqual(first.stable_id, "usb:2040:c220:0013567890")
        self.assertEqual((second.video, second.audio), (str(machine.dev / "video0"), "hw:CARD=Grabber,DEV=0"))
        self.assertEqual(second.stable_id, "usb:1b71:3002:port-1-6")
        self.assertEqual(first.as_dict()["identity"]["vendor_id"], "2040")

    def test_sound_card_is_matched_by_name_when_usb_details_cannot_be_read(self):
        machine = self.machine
        live2 = machine.usb("1-4", "2040", "c220", "USB-Live2")
        machine.video(live2, 3)
        found = machine.devices()[0]  # no /sys/class/sound entries at all
        self.assertEqual((found.audio, found.audio_matched_by), ("hw:CARD=Audio,DEV=0", "name"))

    def test_device_without_any_sound_card_is_listed_without_sound(self):
        machine = self.machine
        machine.cards.write_text(CARDS.splitlines(keepends=True)[0])
        machine.video(machine.usb("1-4", "2040", "c220", "USB Live 2"), 3)
        found = machine.devices()[0]
        self.assertIsNone(found.audio)
        self.assertIsNone(found.audio_matched_by)

    def test_nothing_plugged_in(self):
        self.assertEqual(self.machine.devices(), [])
        self.assertEqual(device.list_capture_devices(self.machine.root / "absent", self.machine.sys), [])

    def test_remembered_device_is_found_again_after_its_video_number_changes(self):
        machine = self.machine
        machine.video(machine.usb("1-6", "1b71", "3002", "Other Grabber"), 0)
        live2 = machine.usb("1-4", "2040", "c220", "USB Live 2", "0013567890")
        machine.video(live2, 5)  # it was /dev/video3 last time
        found = device.find_device(machine.devices(), stable_id="usb:2040:c220:0013567890", video="/dev/video3")
        self.assertEqual(found.label, "USB Live 2")
        self.assertIsNone(device.find_device(machine.devices(), stable_id="usb:dead:beef:1"))
        by_path = device.find_device(machine.devices(), video=str(machine.dev / "video0"))
        self.assertEqual(by_path.label, "Other Grabber")


def finished(returncode=0, frames=75, log=""):
    return SimpleNamespace(returncode=returncode, stdout=f"frame=10\nprogress=continue\nframe={frames}\n", stderr=log)


class DeviceTest(unittest.TestCase):
    present = device.CaptureDevice("USB Live 2", "/dev/null", "hw:CARD=Audio,DEV=0")  # any character device

    def test_command_reads_with_the_recorders_settings_and_writes_no_file(self):
        command = device.device_test_command(self.present, seconds=3, channel=1)
        self.assertEqual(command[-3:], ["-f", "null", "-"])
        self.assertIn("yuyv422", command)
        self.assertEqual(command[command.index("-channel") + 1], "1")
        self.assertEqual(command.count("-i"), 2)
        silent = device.CaptureDevice("x", "/dev/null", None)
        self.assertEqual(device.device_test_command(silent).count("-i"), 1)

    def test_working_device(self):
        result = device.check_device(self.present, run=lambda *a, **k: finished())
        self.assertEqual((result["ok"], result["frames"], result["problems"]), (True, 75, []))

    def test_unplugged_device_is_not_opened(self):
        gone = device.CaptureDevice("USB Live 2", "/dev/video-absent", "hw:CARD=Audio,DEV=0")
        result = device.check_device(gone, run=lambda *a, **k: self.fail("FFmpeg must not be started"))
        self.assertFalse(result["ok"])
        self.assertIn("not connected", result["problems"][0])

    def test_busy_device(self):
        log = "[video4linux2,v4l2 @ 0x1] ioctl(VIDIOC_STREAMON): Device or resource busy\n"
        result = device.check_device(self.present, run=lambda *a, **k: finished(1, 0, log))
        self.assertFalse(result["ok"])
        self.assertIn("in use", result["problems"][0])
        self.assertIn("busy", result["log_tail"])

    def test_permission_problem(self):
        log = "[video4linux2,v4l2 @ 0x1] Cannot open video device /dev/video3: Permission denied\n"
        result = device.check_device(self.present, run=lambda *a, **k: finished(1, 0, log))
        self.assertIn("not allowed", result["problems"][0])

    def test_unexplained_failure_still_fails(self):
        result = device.check_device(self.present, run=lambda *a, **k: finished(1, 0, "something odd\n"))
        self.assertFalse(result["ok"])
        self.assertIn("exit status 1", result["problems"][0])

    def test_too_few_pictures(self):
        result = device.check_device(self.present, run=lambda *a, **k: finished(0, 12))
        self.assertFalse(result["ok"])
        self.assertIn("Only 12 of about 75", result["problems"][0])

    def test_no_sound_card_is_a_problem_even_when_pictures_arrive(self):
        silent = device.CaptureDevice("x", "/dev/null", None)
        result = device.check_device(silent, run=lambda *a, **k: finished())
        self.assertFalse(result["ok"])
        self.assertIn("no sound", result["problems"][0])

    def test_hung_device_and_missing_ffmpeg(self):
        def hang(*arguments, **options):
            raise subprocess.TimeoutExpired("ffmpeg", 23)

        self.assertIn("did not answer", device.check_device(self.present, run=hang)["problems"][0])
        result = device.check_device(self.present, ffmpeg="/nonexistent/ffmpeg")
        self.assertEqual(result["problems"], ["FFmpeg is not installed."])


if __name__ == "__main__":
    unittest.main()
