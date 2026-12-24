import errno
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path

import faults  # noqa: F401  (puts src/ on the path)

from capture.reliability import disk
from capture.reliability.disk import DiskMonitor, DiskPolicy

Usage = namedtuple("Usage", "total used free")
GB = 1024**3
RATE = disk.MASTER_BYTES_PER_SECOND


class FakeDisk:
    """A disk that fills as the master grows; can also vanish or turn read-only."""

    def __init__(self, free):
        self.free, self.state, self.written = free, disk.STORAGE_OK, 0

    def write(self, count):
        self.free -= count
        self.written += count

    def usage(self, _path):
        if self.state == disk.STORAGE_MISSING:
            raise FileNotFoundError("gone")
        return Usage(100 * GB, 0, self.free)

    def storage(self, _path):
        return self.state


class Preflight(unittest.TestCase):
    def check(self, free, seconds=None, **policy):
        fake = FakeDisk(free)
        return disk.preflight("/captures", seconds, DiskPolicy(**policy), fake.usage, fake.storage)

    def test_fat32_is_refused_up_front_unless_the_timer_keeps_the_file_under_4_gb(self):
        fake = FakeDisk(500 * GB)

        def check(seconds):
            return disk.preflight("/media/usb", seconds, DiskPolicy(), fake.usage, fake.storage, lambda _f: 2**32 - 1)

        open_ended = check(None)
        self.assertEqual((open_ended.level, open_ended.storage), (disk.STOP, disk.STORAGE_FILE_LIMIT))
        self.assertIn("FAT32", open_ended.message)
        self.assertIn("about 17 minutes", open_ended.message)
        self.assertEqual(check(3 * 3600).storage, disk.STORAGE_FILE_LIMIT)
        self.assertEqual(check(10 * 60).storage, disk.STORAGE_OK)

    def test_the_drive_format_is_read_from_the_mount_table(self):
        with tempfile.TemporaryDirectory() as folder:
            table = Path(folder) / "mountinfo"
            table.write_text(
                "25 1 8:2 / / rw,relatime shared:1 - ext4 /dev/sda2 rw\n"
                "90 25 8:17 / /run/media/me/USB\\040STICK rw,nosuid shared:50 - vfat /dev/sdb1 rw,uid=1000\n"
                "91 25 8:33 / /run/media/me/Big rw,nosuid shared:51 - exfat /dev/sdc1 rw\n"
                "92 25 8:49 / /run/media/me/Win rw,nosuid shared:52 - fuseblk /dev/sdd1 rw\n"
            )
            self.assertEqual(disk.filesystem_type("/run/media/me/USB STICK/captures/new", table), "vfat")
            self.assertEqual(disk.file_size_limit("/run/media/me/USB STICK/captures", table), 2**32 - 1)
            self.assertEqual(disk.filesystem_type("/home/me/Videos", table), "ext4")
            for fine in ("/home/me/Videos", "/run/media/me/Big/x", "/run/media/me/Win/x"):
                self.assertIsNone(disk.file_size_limit(fine, table))
            self.assertIsNone(disk.file_size_limit("/home", Path(folder) / "no-such-table"))

    def test_estimate_has_headroom(self):
        self.assertEqual(disk.estimate_bytes(3600), int(3600 * RATE * 1.25))

    def test_enough_space(self):
        status = self.check(60 * GB, seconds=3 * 3600)
        self.assertEqual((status.level, status.message), (disk.OK, ""))

    def test_too_little_for_the_requested_tape(self):
        status = self.check(20 * GB, seconds=3 * 3600)
        self.assertEqual(status.level, disk.STOP)
        self.assertIn("Not enough space", status.message)

    def test_reserve_is_not_counted_as_recording_space(self):
        needed = disk.estimate_bytes(600)
        self.assertNotEqual(self.check(needed + GB, 600, reserve_bytes=GB).level, disk.STOP)
        self.assertEqual(self.check(needed + GB - 1, 600, reserve_bytes=GB).level, disk.STOP)

    def test_open_ended_recording_warns_by_time_left(self):
        self.assertEqual(self.check(int(20 * 60 * RATE * 1.25) + 512 * 1024**2).level, disk.WARNING)
        self.assertEqual(self.check(100 * 1024**2).level, disk.STOP)

    def test_missing_and_read_only_folders(self):
        for state, word in ((disk.STORAGE_MISSING, "not available"), (disk.STORAGE_READ_ONLY, "read-only")):
            fake = FakeDisk(60 * GB)
            fake.state = state
            status = disk.preflight("/captures", 60, DiskPolicy(), fake.usage, fake.storage)
            self.assertEqual((status.level, status.storage), (disk.STOP, state))
            self.assertIn(word, status.message)

    def test_real_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(disk.storage_state(folder), disk.STORAGE_OK)
            self.assertEqual(disk.storage_state(Path(folder) / "absent"), disk.STORAGE_MISSING)
            self.assertIn(disk.preflight(Path(folder) / "new" / "session").storage, (disk.STORAGE_OK,))

    def test_policy_rejects_nonsense(self):
        with self.assertRaises(ValueError):
            DiskPolicy(warning_minutes=5, critical_minutes=10)


class Monitor(unittest.TestCase):
    def record(self, free, rate=RATE, seconds=4000, policy=disk.DEFAULT_POLICY, fake=None):
        """Simulate a recording second by second; return the levels seen and the stop state."""
        fake = fake or FakeDisk(free)
        monitor = DiskMonitor("/captures", policy, fake.usage, fake.storage)
        levels = []
        for second in range(seconds):
            status = monitor.sample(second, fake.written)
            if not levels or levels[-1] != status.level:
                levels.append(status.level)
            if status.level == disk.STOP:
                return levels, status, fake, second
            fake.write(int(rate))
        return levels, status, fake, seconds

    def test_warns_then_stops_with_the_reserve_intact(self):
        policy = DiskPolicy(warning_minutes=30, critical_minutes=10, reserve_bytes=GB)
        levels, status, fake, _ = self.record(int(45 * 60 * RATE) + GB, policy=policy)
        self.assertEqual(levels, [disk.OK, disk.WARNING, disk.CRITICAL, disk.STOP])
        self.assertGreaterEqual(fake.free, GB)  # the finalisation reserve was never touched
        self.assertLess(fake.free, GB + 25 * RATE)  # and almost no recording time was wasted
        self.assertIn("stopped now", status.message)

    def test_faster_growth_than_expected_stops_sooner(self):
        # Noisy tape: the master grows at twice the expected rate. The measured rate must be used.
        policy = DiskPolicy(reserve_bytes=GB)
        _, _, fake, second = self.record(int(20 * 60 * RATE) + GB, rate=2 * RATE, policy=policy)
        self.assertGreaterEqual(fake.free, GB)
        self.assertLess(second, 20 * 60 / 2 + 5)

    def test_slow_start_cannot_hide_the_limit(self):
        policy = DiskPolicy(reserve_bytes=GB)
        _, status, fake, _ = self.record(int(2 * 60 * RATE) + GB, rate=RATE / 100, seconds=300, policy=policy)
        self.assertGreaterEqual(status.bytes_per_second, RATE / 2)

    def test_plenty_of_space_stays_quiet(self):
        levels, status, _, _ = self.record(500 * GB, seconds=600)
        self.assertEqual(levels, [disk.OK])
        self.assertGreater(status.seconds_remaining, 24 * 3600)

    def test_drive_disappears_mid_recording(self):
        fake = FakeDisk(500 * GB)
        monitor = DiskMonitor("/captures", DiskPolicy(), fake.usage, fake.storage)
        self.assertEqual(monitor.sample(0, 0).level, disk.OK)
        fake.state = disk.STORAGE_MISSING
        status = monitor.sample(1, 100)
        self.assertEqual((status.level, status.storage), (disk.STOP, disk.STORAGE_MISSING))
        self.assertIn("already written is kept", status.message)

    def test_usage_error_counts_as_missing(self):
        def broken(_path):
            raise OSError(errno.EIO, "I/O error")

        status = DiskMonitor("/captures", usage=broken, state=lambda _path: disk.STORAGE_OK).sample(0, 0)
        self.assertEqual((status.level, status.storage), (disk.STOP, disk.STORAGE_MISSING))

    def test_drive_turns_read_only(self):
        fake = FakeDisk(500 * GB)
        fake.state = disk.STORAGE_READ_ONLY
        status = DiskMonitor("/captures", DiskPolicy(), fake.usage, fake.storage).sample(0, 0)
        self.assertEqual((status.level, status.storage), (disk.STOP, disk.STORAGE_READ_ONLY))


class WriteErrors(unittest.TestCase):
    def test_os_errors(self):
        for number, kind in (
            (errno.ENOSPC, "disk_full"),
            (errno.EROFS, "read_only"),
            (errno.EIO, "storage_disconnected"),
            (errno.ENOENT, "storage_disconnected"),
        ):
            self.assertEqual(disk.classify_write_error(OSError(number, "x"))[0], kind)
        self.assertIsNone(disk.classify_write_error(OSError(errno.EACCES, "x")))

    def test_ffmpeg_log_lines(self):
        for line, kind in (
            ("[out#0/matroska @ 0x55] Error writing trailer: No space left on device", "disk_full"),
            ("av_interleaved_write_frame(): No space left on device", "disk_full"),
            (
                "[vost#0:0/ffv1 @ 0x1] Error submitting a packet to the muxer: Input/output error",
                "storage_disconnected",
            ),
            ("[out#0/matroska @ 0x55] Error opening output file master.mkv: Read-only file system", "read_only"),
        ):
            self.assertEqual(disk.classify_write_error(line)[0], kind, line)

    def test_input_side_errors_are_not_storage_failures(self):
        self.assertIsNone(
            disk.classify_write_error("[in#0/video4linux2 @ 0x1] Error during demuxing: Input/output error")
        )
        self.assertIsNone(disk.classify_write_error("frame=  100 fps= 25 q=-0.0 size=    1024kB"))


class NoOverwrite(unittest.TestCase):
    def test_new_session_folder_never_reuses_a_name(self):
        with tempfile.TemporaryDirectory() as root:
            first = disk.new_session_folder(root, "Tape 12")
            (first / "master.mkv").write_text("precious")
            second = disk.new_session_folder(root, "Tape 12")
            third = disk.new_session_folder(root, "Tape 12")
            self.assertEqual([p.name for p in (first, second, third)], ["Tape 12", "Tape 12 (2)", "Tape 12 (3)"])
            self.assertEqual((first / "master.mkv").read_text(), "precious")

    def test_refuse_overwrite(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "master.mkv"
            self.assertEqual(disk.refuse_overwrite(target), target)
            target.write_text("x")
            with self.assertRaises(FileExistsError):
                disk.refuse_overwrite(target)
            (Path(root) / "dangling").symlink_to(Path(root) / "nowhere")
            with self.assertRaises(FileExistsError):
                disk.refuse_overwrite(Path(root) / "dangling")


if __name__ == "__main__":
    unittest.main()
