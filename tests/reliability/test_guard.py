import json
import os
import random
import shutil
import struct
import tempfile
import time
import types
import unittest
from collections import namedtuple
from pathlib import Path

import faults  # noqa: F401

from capture.recording.guard import DISK_STOP_REASON, STORAGE_STOP_REASON, RecordingGuard
from capture.recovery import inspect_session, marker_status
from capture.reliability import disk
from capture.reliability.disk import DiskMonitor, DiskPolicy

Usage = namedtuple("Usage", "total used free")
W, H = 320, 240


class Stop:
    reason = ""

    def request(self, reason):
        self.reason = self.reason or reason


class FakeInhibitor:
    problem = None
    held = False

    def acquire(self):
        self.held = True
        return True

    def release(self):
        self.held = False


class FakePresence:
    connected = True

    def status(self):
        return {"video": self.connected, "audio": self.connected, "connected": self.connected}


def picture(seed):
    return random.Random(seed).randbytes(W * H * 3)


class Guard(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.session = Path(folder.name) / "Tape 1"
        self.session.mkdir()
        self.free = 500 * 1024**3
        self.storage = disk.STORAGE_OK
        self.stop, self.inhibitor, self.presence = Stop(), FakeInhibitor(), FakePresence()
        self.snapshots, self.changes = [], []
        monitor = DiskMonitor(
            self.session,
            DiskPolicy(),
            usage=lambda _path: Usage(0, 0, self.free),
            state=lambda _path: self.storage,
        )
        self.guard = RecordingGuard(
            self.session,
            self.stop,
            disk_monitor=monitor,
            inhibitor=self.inhibitor,
            device_presence=self.presence,
            on_health=self.snapshots.append,
            on_event=lambda event, change: self.changes.append((event.kind, change)),
        )
        self.packets = (self.session / "packets.jsonl").open("w")
        self.addCleanup(self.packets.close)
        self.master = (self.session / "master.mkv").open("wb")
        self.addCleanup(self.master.close)
        self.now = 0.0
        self.written = 0.0  # media seconds on disk

    def run_recorder(self, seconds, writing=True, drop_video=(), silent=False, stopping=""):
        """Imitate the recorder's callbacks: 12.5 preview frames a second, status twice a second."""
        for _ in range(round(seconds * 2)):
            self.now += 0.5
            if writing:
                for frame in range(round(self.written * 25), round((self.written + 0.5) * 25)):
                    if frame not in drop_video:
                        line = {"stream_index": "0", "pts_time": f"{frame / 25:.6f}", "duration_time": "0.040000"}
                        self.packets.write(json.dumps({"observed_at": self.now, **line, "size": "20000"}) + "\n")
                for packet in range(round(self.written * 48000 / 960), round((self.written + 0.5) * 48000 / 960)):
                    line = {"stream_index": "1", "pts_time": f"{packet * 0.02:.6f}", "duration_time": "0.020000"}
                    self.packets.write(json.dumps({"observed_at": self.now, **line, "size": "3840"}) + "\n")
                self.written += 0.5
                self.master.write(bytes(1600))
            self.packets.flush()
            self.master.flush()
            for index in range(6):
                self.guard.frame(picture(self.now * 100 + index))
            self.guard.audio(struct.pack("<4h", *([0, 0, 0, 0] if silent else [4000, -4000, 3000, -3000])))
            position = self.written - 0.02
            self.guard.status(
                {"elapsed": self.now, "stopping": stopping, "on_disk": {"video": position, "audio": position}}
            )

    def test_clean_recording(self):
        self.guard.start()
        self.assertEqual(marker_status(self.session)[0], "live")
        self.assertTrue(self.inhibitor.held)
        self.assertEqual(inspect_session(self.session).status, "active")
        self.run_recorder(10)
        report = {}
        summary = self.guard.finish(report)
        self.assertIs(report["reliability"], summary)
        self.assertEqual(marker_status(self.session)[0], "absent")
        self.assertFalse(self.inhibitor.held)
        self.assertEqual((self.stop.reason, summary["warnings"], summary["internal_errors"]), ("", [], 0))
        self.assertEqual(summary["signal_events"], 0)
        self.assertFalse((self.session / "evidence").exists())
        health = summary["health"]
        self.assertEqual((health["video_frames"], health["missing_frames"]), (250, 0))
        self.assertEqual(health["audio_sample_pairs"], 480000)
        self.assertAlmostEqual(health["frames_per_second"], 25.0, places=3)
        self.assertEqual((health["disk_level"], health["device_connected"]), ("ok", True))
        self.assertEqual(len(self.snapshots), 20)
        json.dumps(report)

    def test_low_disk_requests_one_graceful_stop(self):
        self.guard.start()
        self.run_recorder(3)
        self.free = 100 * 1024**2  # less than the finalisation reserve
        self.run_recorder(2)
        self.assertEqual(self.stop.reason, DISK_STOP_REASON)
        summary = self.guard.finish({})
        self.assertAlmostEqual(summary["disk_stop"]["at_seconds"], 3.5)
        self.assertIn("almost full", summary["warnings"][0])

    def test_drive_disappearing_requests_stop_with_its_own_reason(self):
        self.guard.start()
        self.run_recorder(2)
        self.storage = disk.STORAGE_MISSING
        self.run_recorder(1, writing=False)
        self.assertEqual(self.stop.reason, STORAGE_STOP_REASON)
        self.guard.finish()

    def test_master_stall_and_dropped_frames_become_saved_events(self):
        self.guard.start()
        self.run_recorder(4, drop_video={60, 61})
        self.run_recorder(4, writing=False)  # nothing reaches the disk
        self.run_recorder(3)
        summary = self.guard.finish({})
        saved = json.loads((self.session / "evidence" / "signal-events.json").read_text())
        kinds = [event["kind"] for event in saved["events"]]
        self.assertEqual(sorted(kinds), ["timestamp_discontinuity", "write_stall"])
        stall = next(event for event in saved["events"] if event["kind"] == "write_stall")
        self.assertAlmostEqual(stall["start"], 4.0, delta=0.01)
        self.assertAlmostEqual(stall["end"], 8.5, delta=0.01)
        self.assertEqual(summary["proven_events"], 2)
        self.assertEqual(summary["health"]["missing_frames"], 2)
        self.assertIn(("write_stall", "ended"), self.changes)

    def test_startup_and_finalisation_pauses_are_not_stalls(self):
        self.guard.start()
        for step in range(1, 9):  # four seconds before the device delivers anything
            self.guard.status({"elapsed": step * 0.5, "stopping": "", "on_disk": {}})
        self.now = 4.0
        self.run_recorder(3)
        self.run_recorder(5, writing=False, stopping="stop button")
        self.assertEqual(self.guard.finish({})["signal_events"], 0)

    def test_device_disconnection_is_recorded_and_recording_is_left_to_finalise(self):
        self.guard.start()
        self.run_recorder(3)
        self.presence.connected = False
        self.run_recorder(3)
        self.assertEqual(self.stop.reason, "")  # the guard never stops a capture for this itself
        self.assertFalse(self.snapshots[-1].device_connected)
        self.presence.connected = True
        self.run_recorder(3)
        summary = self.guard.finish({})
        saved = json.loads((self.session / "evidence" / "signal-events.json").read_text())
        (event,) = saved["events"]
        self.assertEqual((event["kind"], event["detail"]["cause"]), ("capture_interruption", "device_disconnected"))
        self.assertIsNotNone(event["end"])
        self.assertIn("disconnected", summary["warnings"][0])

    def test_failure_cause_is_read_from_the_capture_log(self):
        (self.session / "capture.log").write_text(
            "[out#0/matroska @ 0x1] Error writing trailer: No space left on device\n"
        )
        with self.guard:
            self.run_recorder(1)
        self.assertEqual(self.guard.finish()["failure_causes"][0]["kind"], "disk_full")

    def test_monitoring_errors_never_reach_the_recorder(self):
        self.guard.start()
        self.guard.signal = types.SimpleNamespace()  # every signal call now raises AttributeError
        with self.assertLogs("capture.reliability", level="ERROR"):
            self.guard.frame(b"short")
            self.guard.audio(b"\x00\x01")
            self.run_recorder(1)
        self.assertGreater(self.guard.internal_errors, 0)
        self.assertEqual(self.stop.reason, "")
        self.assertGreater(self.guard.finish({})["internal_errors"], 0)
        self.assertEqual(marker_status(self.session)[0], "absent")

    def test_inhibitor_problem_is_a_warning(self):
        self.inhibitor.acquire = lambda: False
        self.inhibitor.problem = "systemd-inhibit is not installed, so the computer may suspend while recording."
        with self.assertLogs("capture.reliability", level="WARNING"):
            self.guard.start()
        self.assertIn("may suspend", self.guard.finish()["warnings"][0])


def engine():
    """The real recorder, when this machine's FFmpeg can run it (CI and the workstation)."""
    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe", "stdbuf")) or os.name != "posix":
        raise unittest.SkipTest("Linux FFmpeg tools required")
    from capture.engine import hardware_capture as hardware
    from capture.engine import preview_check

    try:
        preview_check.check_capabilities(hardware=False, analysis=True)
    except RuntimeError as error:
        raise unittest.SkipTest(f"This FFmpeg cannot run the recorder: {str(error)[:120]}") from error
    return hardware


class Forward:
    """What the app's recorder wrapper does: pass the engine's callbacks to the guard."""

    def __init__(self, guard):
        self.guard, self.frames = guard, 0

    def frame(self, pixels):
        self.frames += 1
        self.guard.frame(pixels)

    def audio(self, samples):
        self.guard.audio(samples)

    def status(self, values):
        self.guard.status(values)


class GuardWithTheRealRecorder(unittest.TestCase):
    """Synthetic input through the unmodified engine, with the guard attached."""

    def record(self, session, duration, **guard_options):
        hardware = engine()
        args = hardware.parse_args(
            ["--synthetic", "--headless", "--duration", str(duration), "--stall-after", "0", "--output", str(session)]
        )
        args.meter = True
        hardware.preflight(args)
        session.mkdir(parents=True)
        origin = time.time()
        command = hardware.capture_command(args, origin)
        hardware.write_json(session / "session.json", {"arguments": vars(args), "wallclock_origin": origin})
        stop = hardware.StopRequest()
        guard = RecordingGuard(session, stop, inhibitor=FakeInhibitor(), **guard_options).start()
        ui = Forward(guard)
        report = hardware.record(args, origin, command, ui=ui, stop=stop)
        guard.finish(report)
        hardware.write_json(session / "report.json", report)
        hardware.validate_session(args, origin, report)
        return report, ui

    def test_guard_does_not_disturb_a_passing_capture(self):
        with tempfile.TemporaryDirectory() as folder:
            report, ui = self.record(Path(folder) / "tape", 12)
            self.assertEqual((report["automatic_checks"], report["errors"]), ("pass", []))
            reliability = report["reliability"]
            self.assertEqual((reliability["internal_errors"], reliability["proven_events"]), (0, 0))
            health = reliability["health"]
            self.assertGreater(ui.frames, 50)
            packets = (Path(folder) / "tape" / "packets.jsonl").read_text()
            detail = (reliability["packet_lines"], reliability["unreadable_packet_lines"], len(packets), packets[:300])
            self.assertGreater(health["video_frames"], 200, detail)
            self.assertEqual((health["missing_frames"], health["timestamp_discontinuities"]), (0, 0))
            self.assertAlmostEqual(health["frames_per_second"], 25.0, delta=0.2)
            # Not asserted: the final meter level (the last block before shutdown can be a few
            # samples at a zero crossing) and suspected events (the test picture is mostly still
            # colour bars, which is correctly noted as a possibly frozen picture). No proven
            # event may be raised, which is checked above.
            self.assertIn("left_peak_dbfs", health)
            self.assertEqual(marker_status(Path(folder) / "tape")[0], "absent")

    def test_low_disk_stop_still_finalises_and_passes_the_audit(self):
        with tempfile.TemporaryDirectory() as folder:
            session = Path(folder) / "tape"
            started = time.monotonic()

            def usage(_path):  # plenty of space for five seconds, then almost none
                return Usage(0, 0, 500 * 1024**3 if time.monotonic() - started < 5 else 64 * 1024**2)

            monitor = DiskMonitor(session, DiskPolicy(), usage=usage, state=lambda _path: disk.STORAGE_OK)
            report, _ = self.record(session, 0, disk_monitor=monitor)
            self.assertEqual(report["stop"]["reason"], DISK_STOP_REASON)
            self.assertTrue(report["clean_exit"])
            self.assertEqual(report["errors"], [])
            self.assertEqual(report["automatic_checks"], "pass")  # stopped early, but what was kept is intact
            self.assertEqual(inspect_session(session, now=time.time() + 60).master["state"], "finalized")
            self.assertIn("disk_stop", report["reliability"])


if __name__ == "__main__":
    unittest.main()
