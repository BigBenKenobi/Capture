"""The failure-injection matrix from plan section 2.11, one test per row.

Rows whose mechanics are covered in depth elsewhere point there; this file
keeps the whole matrix visible in one place and adds the end-to-end cases that
combine several modules. All of it is synthetic. The physical versions of the
USB, composite and power rows stay pending until run on the Fedora workstation.
"""

import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import faults

from capture.recovery import inspect_session, recover_session, scan_library
from capture.reliability import disk, jobs
from capture.reliability.device import classify_capture_failure, continuation_folder
from capture.reliability.jobs import BackgroundRunner, JobQueue
from capture.reliability.signal_events import SignalMonitor


@unittest.skipUnless(faults.HAVE_FFMPEG, "FFmpeg is required")
class FailureMatrix(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)

    def recovered(self, session):
        before = faults.sha256(session / "master.mkv")
        result = recover_session(session)
        self.assertEqual(result["outcome"], "recovered", result["problems"])
        self.assertEqual(faults.sha256(session / "master.mkv"), before)
        self.assertFalse(result["clean_uninterrupted_capture"])
        return result

    def test_application_crash__interrupted_session_discovered(self):
        session = faults.old(faults.application_crash(self.root / "tape"))
        (finding,) = scan_library(self.root)
        self.assertEqual((finding.status, finding.needs_recovery), ("interrupted", True))
        self.recovered(session)

    def test_ffmpeg_crash__surviving_files_preserved(self):
        session = faults.old(faults.ffmpeg_crash(self.root / "tape"))
        before = {path.name: faults.sha256(path) for path in session.iterdir()}
        result = self.recovered(session)
        self.assertEqual(result["content_check"], "matches_input_audit")
        for name, digest in before.items():
            self.assertEqual(faults.sha256(session / name), digest, name)

    def test_usb_removal__partial_recording_retained(self):
        # Synthetic stand-in: the capture process dies with the device error in its log.
        session = faults.ffmpeg_crash(self.root / "Tape 7")
        with (session / "capture.log").open("a") as log:
            log.write("[video4linux2,v4l2 @ 0x1] ioctl(VIDIOC_DQBUF): No such device\n")
        (cause,) = classify_capture_failure((session / "capture.log").read_text(errors="replace"))
        self.assertEqual(cause["kind"], "device_disconnected")
        self.assertGreater(self.recovered(faults.old(session))["survived_seconds"], 0.3)
        self.assertEqual(continuation_folder(session, cause["kind"]).name, "Tape 7 part 2")

    def test_composite_removal_and_signal_restored(self):
        # See test_signal_events: Monitor.test_composite_lead_removed_then_restored and
        # RealPictures.test_generated_programme_blue_screen_and_recovery.
        from test_signal_events import Monitor

        case = Monitor()
        case.setUp()
        case.test_composite_lead_removed_then_restored()

    def test_low_disk_space__controlled_stop(self):
        # A real recording, with the free space counted down as its master grows.
        session = self.root / "tape"
        process = faults.start_recording(session)
        try:
            faults.wait_for_master(session, 200_000)
            budget = 3_000_000 + (session / "master.mkv").stat().st_size
            reserve = 1_000_000

            class Usage:
                @property
                def free(self):
                    return budget - (session / "master.mkv").stat().st_size

            policy = disk.DiskPolicy(
                warning_minutes=0, critical_minutes=0, reserve_bytes=reserve, stop_margin_seconds=1
            )
            monitor = disk.DiskMonitor(
                session, policy, usage=lambda _path: Usage(), initial_rate=disk.MASTER_BYTES_PER_SECOND / 8
            )
            started = time.monotonic()
            while monitor.sample(time.monotonic() - started, (session / "master.mkv").stat().st_size).level != "stop":
                self.assertLess(time.monotonic() - started, 60, "the monitor never asked for a stop")
                time.sleep(0.1)
            process.send_signal(subprocess.signal.SIGINT)  # the recorder's graceful stop
            process.wait(timeout=30)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        self.assertGreater(Usage().free, 0)  # the master was finalised inside the reserve
        self.assertEqual(inspect_session(session, now=time.time() + 60).master["state"], "finalized")

    def test_disk_full__recoverable_files_preserved(self):
        # FFmpeg's writes to the master start failing mid-recording, as they do when the disk
        # fills. FFmpeg 6.1 was observed to keep running in that state (its other outputs carry
        # on), so the stop has to come from noticing that the master stopped growing.
        session = self.root / "tape"
        process = faults.start_recording(session, limit_bytes=1_500_000)
        monitor, started = SignalMonitor(), time.monotonic()
        try:
            while not monitor.active():
                now = time.monotonic() - started
                self.assertLess(now, 60, "the stalled master was never noticed")
                written = (session / "master.mkv").stat().st_size if (session / "master.mkv").exists() else None
                monitor.master_progress(now, written, written)
                time.sleep(0.1)
            if process.poll() is None:  # FFmpeg 6.1 carries on; a build that exits by itself is fine too.
                process.send_signal(subprocess.signal.SIGINT)
            process.wait(timeout=30)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        self.assertEqual([event.kind for event in monitor.active()], ["write_stall"])
        log = (session / "capture.log").read_text(errors="replace")
        self.assertEqual(disk.classify_write_error(log)[0], "disk_full", log[-400:])
        self.assertEqual(inspect_session(faults.old(session)).master["state"], "unfinalized")
        result = self.recovered(session)
        self.assertEqual(result["content_check"], "matches_input_audit")
        self.assertGreater(result["survived"]["video"]["packets"], 5)

    def test_disk_full__real_enospc_is_recognised(self):
        run = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-f", "lavfi", "-i", "testsrc2=size=720x576:rate=25"]
            + ["-t", "2", "-c:v", "ffv1", "-f", "matroska", "/dev/full"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(disk.classify_write_error(run.stderr)[0], "disk_full", run.stderr[-400:])

    def test_storage_disconnected__clear_failure_and_recovery_state(self):
        session = faults.old(faults.ffmpeg_crash(self.root / "tape"))
        gone = self.root / "unplugged-drive" / "tape"
        status = disk.DiskMonitor(gone).sample(0, 0)
        self.assertEqual((status.level, status.storage), ("stop", "missing"))
        self.assertIn("disappeared", status.message)
        self.assertEqual(scan_library(gone.parent), [])  # scanning a missing drive is not an error
        self.assertTrue(inspect_session(session).needs_recovery)  # and once it is back, recovery is offered

    def test_corrupted_metadata__library_remains_operational(self):
        faults.old(faults.corrupt_metadata(faults.complete_session(self.root / "damaged")))
        faults.old(faults.complete_session(self.root / "good"))
        found = {Path(finding.path).name: finding for finding in scan_library(self.root)}
        self.assertEqual(found["good"].status, "complete")
        self.assertEqual(found["damaged"].metadata["session.json"], "damaged")
        self.assertEqual(found["damaged"].master["state"], "finalized")

    def test_interrupted_verification__job_restarts(self):
        # See test_jobs: InterruptedVerification.test_app_crash_mid_verification_restarts_the_job_cleanly.
        from test_jobs import InterruptedVerification

        InterruptedVerification().test_app_crash_mid_verification_restarts_the_job_cleanly()

    def test_conversion_crash__master_remains_untouched(self):
        session = faults.complete_session(self.root / "tape", seconds=4)
        before = {path.name: faults.sha256(path) for path in session.iterdir()}
        output = session / "tape.mp4"
        queue = JobQueue(self.root / "jobs.json")
        runner = BackgroundRunner(queue, self.root / "logs")
        self.addCleanup(runner.shutdown)
        job = queue.add(
            "conversion",
            session,
            ["ffmpeg", "-nostdin", "-n", "-re", "-i", str(session / "master.mkv"), "-c:v", "mpeg4", str(output)],
            outputs=[output],
        )
        runner.poll()
        deadline = time.monotonic() + 30
        while not (output.exists() and output.stat().st_size) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(output.exists())
        subprocess.os.killpg(job.pid, subprocess.signal.SIGKILL)  # the converter crashes mid-file
        while job.state != jobs.FAILED and time.monotonic() < deadline:
            runner.poll()
            time.sleep(0.05)
        self.assertEqual(job.state, jobs.FAILED)
        self.assertFalse(output.exists())  # no half-written copy is left looking finished
        for name, digest in before.items():
            self.assertEqual(faults.sha256(session / name), digest, name)

    def test_power_interruption__recovery_without_overwriting(self):
        complete = faults.complete_session(self.root / "source", seconds=3)
        session = faults.power_cut(self.root / "tape", complete)
        first, second = self.recovered(session), self.recovered(session)
        self.assertNotEqual(first["folder"], second["folder"])
        self.assertTrue((session / first["recovered_file"]).exists())
        self.assertTrue((session / second["recovered_file"]).exists())


if __name__ == "__main__":
    unittest.main()
