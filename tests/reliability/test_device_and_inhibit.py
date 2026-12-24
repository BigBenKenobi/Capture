import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import faults

from capture.reliability import device
from capture.reliability.inhibit import SuspendInhibitor

CARDS = (
    " 0 [PCH            ]: HDA-Intel - HDA Intel PCH\n"
    "                      HDA Intel PCH at 0xf7f10000 irq 33\n"
    " 2 [Audio          ]: USB-Audio - HCW USB-Live2 Audio\n"
)


class Presence(unittest.TestCase):
    def test_alsa_card_by_name_and_number(self):
        with tempfile.TemporaryDirectory() as folder:
            cards = Path(folder) / "cards"
            cards.write_text(CARDS)
            for name, expected in (
                ("hw:CARD=Audio,DEV=0", True),
                ("hw:2,0", True),
                ("hw:CARD=PCH", True),
                ("hw:CARD=Gone,DEV=0", False),
                ("hw:5,0", False),
                ("default", False),
                (None, False),
            ):
                self.assertEqual(device.alsa_card_present(name, cards), expected, name)
            self.assertFalse(device.alsa_card_present("hw:2,0", Path(folder) / "absent"))

    def test_presence_follows_unplugging(self):
        with tempfile.TemporaryDirectory() as folder:
            cards = Path(folder) / "cards"
            cards.write_text(CARDS)
            presence = device.DevicePresence("/dev/null", "hw:CARD=Audio,DEV=0", cards)  # any character device
            self.assertEqual(presence.status(), {"video": True, "audio": True, "connected": True})
            cards.write_text(CARDS.splitlines(keepends=True)[0])  # the USB card left the list
            self.assertEqual(presence.status(), {"video": True, "audio": False, "connected": False})
            self.assertFalse(device.video_device_present(Path(folder) / "video9"))
            self.assertFalse(device.video_device_present(cards))  # a regular file is not a device

    def test_hardware_identity_from_sysfs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            usb = root / "devices/pci0000:00/usb1/1-4"
            interface = usb / "1-4:1.0"
            (interface / "video4linux/video3").mkdir(parents=True)
            (root / "class/video4linux").mkdir(parents=True)
            (root / "class/video4linux/video3").symlink_to(interface / "video4linux/video3")
            (interface / "video4linux/video3/device").symlink_to(interface)
            (interface / "video4linux/video3/name").write_text("Hauppauge USB Live 2\n")
            (root / "bus/usb/drivers/em28xx").mkdir(parents=True)
            (interface / "driver").symlink_to(root / "bus/usb/drivers/em28xx")
            for name, value in (
                ("idVendor", "2040"),
                ("idProduct", "c220"),
                ("serial", "0013567890"),
                ("manufacturer", "Hauppauge"),
                ("product", "USB Live 2"),
            ):
                (usb / name).write_text(value + "\n")
            identity = device.hardware_identity("/dev/video3", sys_root=root)
            self.assertEqual(identity["stable_id"], "usb:2040:c220:0013567890")
            self.assertEqual(
                (identity["driver"], identity["usb_port"], identity["v4l2_name"]),
                ("em28xx", "1-4", "Hauppauge USB Live 2"),
            )
            (usb / "serial").unlink()
            self.assertEqual(
                device.hardware_identity("/dev/video3", sys_root=root)["stable_id"], "usb:2040:c220:port-1-4"
            )
            self.assertIsNone(device.hardware_identity("/dev/video7", sys_root=root))


class FailureCauses(unittest.TestCase):
    def test_log_classification(self):
        log = (
            "[video4linux2,v4l2 @ 0x55d] ioctl(VIDIOC_DQBUF): No such device\n"
            "[in#0/video4linux2 @ 0x55d] Error during demuxing: No such device\n"
            "[alsa @ 0x55e] ALSA read error: Input/output error\n"
        )
        self.assertEqual([cause["kind"] for cause in device.classify_capture_failure(log)], ["device_disconnected"])
        log = "[out#0/matroska @ 0x1] Error writing trailer: No space left on device\n"
        self.assertEqual([cause["kind"] for cause in device.classify_capture_failure(log)], ["disk_full"])
        self.assertEqual(device.classify_capture_failure("Press [q] to stop\nframe= 10 fps=25\n"), [])


class Continuation(unittest.TestCase):
    def test_new_parts_are_linked_to_the_original_session(self):
        with tempfile.TemporaryDirectory() as folder:
            first = Path(folder) / "Tape 12"
            first.mkdir()
            (first / "master.mkv").write_text("part one")
            second = device.continuation_folder(first, "device_disconnected")
            third = device.continuation_folder(second, "device_disconnected")  # asked from the latest part
            self.assertEqual((second.name, third.name), ("Tape 12 part 2", "Tape 12 part 3"))
            index = json.loads((first / "part.json").read_text())
            self.assertEqual(index["parts"], ["Tape 12", "Tape 12 part 2", "Tape 12 part 3"])
            link = json.loads((third / "part.json").read_text())
            self.assertEqual(
                (link["tape_session"], link["part"], link["continues"], link["reason"]),
                ("Tape 12", 3, "Tape 12 part 2", "device_disconnected"),
            )
            self.assertEqual((first / "master.mkv").read_text(), "part one")
            self.assertEqual(sorted(path.name for path in first.iterdir()), ["master.mkv", "part.json"])


FAKE_INHIBIT = """#!/bin/sh
# Stand-in for systemd-inhibit: note the lock, run the command, note the release.
log="$FAKE_INHIBIT_LOG"
for argument in "$@"; do case "$argument" in --*) echo "$argument" >> "$log";; esac; done
while [ "${1#--}" != "$1" ]; do shift; done
echo locked >> "$log"
"$@"
echo released >> "$log"
"""


class Inhibit(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.tool = Path(self.folder.name) / "systemd-inhibit"
        self.tool.write_text(FAKE_INHIBIT)
        self.tool.chmod(self.tool.stat().st_mode | stat.S_IXUSR)
        self.log = Path(self.folder.name) / "log"
        os.environ["FAKE_INHIBIT_LOG"] = str(self.log)
        self.addCleanup(os.environ.pop, "FAKE_INHIBIT_LOG", None)

    def lines(self):
        return self.log.read_text().split("\n")[:-1] if self.log.exists() else []

    def wait_for(self, word, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if word in self.lines():
                return True
            time.sleep(0.02)
        return False

    def test_lock_is_held_for_the_recording_and_released_after(self):
        with SuspendInhibitor(tool=str(self.tool)) as inhibitor:
            self.assertTrue(inhibitor.active)
            self.assertTrue(self.wait_for("locked"))
            self.assertNotIn("released", self.lines())
        self.assertFalse(inhibitor.active)
        self.assertTrue(self.wait_for("released"))
        # Suspend and the laptop lid: the screen may still lock.
        self.assertIn("--what=sleep:handle-lid-switch", self.lines())
        self.assertTrue(inhibitor.lid_blocked)
        self.assertIn("--mode=block", self.lines())

    def test_display_awake_option(self):
        with SuspendInhibitor(display_awake=True, tool=str(self.tool)):
            self.assertTrue(self.wait_for("locked"))
        self.assertIn("--what=sleep:handle-lid-switch:idle", self.lines())

    def test_refused_lid_lock_falls_back_to_the_sleep_lock_with_a_warning(self):
        self.tool.write_text(
            '#!/bin/sh\ncase "$*" in *handle-lid-switch*) echo "Access denied" >&2; exit 1;; esac\n' + FAKE_INHIBIT
        )
        inhibitor = SuspendInhibitor(tool=str(self.tool))
        self.assertTrue(inhibitor.acquire())
        self.assertTrue(inhibitor.active)
        self.assertFalse(inhibitor.lid_blocked)
        self.assertIn("lid open", inhibitor.problem)
        self.assertTrue(self.wait_for("locked"))
        self.assertIn("--what=sleep", self.lines())
        inhibitor.release()

    def test_lock_is_released_when_the_app_is_killed(self):
        code = (
            "import sys, time; sys.path.insert(0, sys.argv[1]);"
            "from capture.reliability.inhibit import SuspendInhibitor;"
            "i = SuspendInhibitor(tool=sys.argv[2]); i.acquire(); print('held', flush=True); time.sleep(60)"
        )
        app = subprocess.Popen([sys.executable, "-c", code, str(faults.SRC), str(self.tool)], stdout=subprocess.PIPE)
        self.assertEqual(app.stdout.readline().strip(), b"held")
        self.assertTrue(self.wait_for("locked"))
        app.send_signal(signal.SIGKILL)  # a crash: no clean-up code runs
        app.wait()
        app.stdout.close()
        self.assertTrue(self.wait_for("released"), "the inhibitor outlived the crashed app")

    def test_missing_tool_is_a_warning_not_a_failure(self):
        inhibitor = SuspendInhibitor(tool=str(Path(self.folder.name) / "absent"))
        self.assertFalse(inhibitor.acquire())
        self.assertIn("may suspend", inhibitor.problem)
        inhibitor.release()

    def test_refused_lock_is_reported(self):
        self.tool.write_text("#!/bin/sh\necho 'Failed to inhibit: Access denied' >&2\nexit 1\n")
        inhibitor = SuspendInhibitor(tool=str(self.tool))
        self.assertFalse(inhibitor.acquire())
        self.assertIn("Access denied", inhibitor.problem)
        self.assertFalse(inhibitor.active)

    def test_acquire_twice_and_release_twice_are_harmless(self):
        inhibitor = SuspendInhibitor(tool=str(self.tool))
        self.assertTrue(inhibitor.acquire())
        first = inhibitor.process
        self.assertTrue(inhibitor.acquire())
        self.assertIs(inhibitor.process, first)
        inhibitor.release()
        inhibitor.release()
        self.assertEqual(self.lines().count("locked"), 1)


if __name__ == "__main__":
    unittest.main()
