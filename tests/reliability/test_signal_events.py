import json
import random
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

import faults

from capture.reliability.health import HealthTracker
from capture.reliability.signal_events import PROVEN, SUSPECTED, SignalMonitor, analyse_audio, analyse_frame

W, H = 320, 240
FRAME = 1 / 12.5  # the preview's frame interval


def solid(r, g, b):
    return bytes((r, g, b)) * (W * H)


def noisy(seed):
    """A busy picture that differs for every seed."""
    return random.Random(seed).randbytes(W * H * 3)


def dark_scene():
    """Very dark, but with shapes in it: columns from near black to dim grey."""
    return bytes(value for x in range(W) for value in (4 + x // 8,) * 3) * H


def tone(peak, samples=800):
    return struct.pack(f"<{samples * 2}h", *([peak, -peak] * samples))


class Analysis(unittest.TestCase):
    def test_frame_statistics(self):
        blue = analyse_frame(solid(10, 20, 200), W, H)
        self.assertEqual((round(blue.red), round(blue.green), round(blue.blue)), (10, 20, 200))
        self.assertEqual(blue.deviation, 0)
        self.assertGreaterEqual(len(blue.signature), 24 * 18)
        self.assertGreater(analyse_frame(noisy(1), W, H).deviation, 10)

    def test_audio_peaks(self):
        self.assertEqual(analyse_audio(struct.pack("<6h", 100, -5, -3000, 7, 20, -9)), (3000, 9))
        self.assertEqual(analyse_audio(b""), (0, 0))
        self.assertEqual(analyse_audio(struct.pack("<2h", -32768, 0) + b"\x01"), (32768, 0))


class Monitor(unittest.TestCase):
    def setUp(self):
        self.changes = []
        self.monitor = SignalMonitor(on_change=lambda event, change: self.changes.append((event.kind, change)))
        self.now = 0.0

    def play(self, seconds, picture=None, peak=4000):
        """Feed ``seconds`` of preview frames and meter audio. ``picture`` None = moving noise."""
        for _ in range(round(seconds / FRAME)):
            self.now += FRAME
            pixels = picture if picture is not None else noisy(self.now)
            self.monitor.video_frame(self.now, analyse_frame(pixels, W, H))
            if peak is not None:
                self.monitor.audio_levels(self.now, *analyse_audio(tone(peak)))

    def kinds(self):
        return [event.kind for event in self.monitor.events]

    def test_normal_programme_raises_nothing(self):
        self.play(20)
        self.assertEqual(self.monitor.events, [])

    def test_composite_lead_removed_then_restored(self):
        self.play(5)
        self.play(8, picture=solid(8, 8, 200), peak=0)  # deck's blue screen, no sound
        self.play(5)
        events = {event.kind: event for event in self.monitor.events}
        self.assertEqual(sorted(events), ["blue_screen", "signal_loss"])
        blue = events["blue_screen"]
        self.assertAlmostEqual(blue.start, 5.0, delta=0.2)  # when it began, not when it was noticed
        self.assertAlmostEqual(blue.end, 13.0, delta=0.2)  # recovery detected
        self.assertEqual(blue.detail["certainty"], SUSPECTED)
        self.assertIn(("blue_screen", "started"), self.changes)
        self.assertIn(("blue_screen", "ended"), self.changes)
        self.assertEqual(self.monitor.active(), [])

    def test_black_picture_is_only_suspected_and_dark_scene_is_not_flagged(self):
        self.play(3)
        self.play(4, picture=dark_scene())  # dark, but not featureless
        self.assertEqual(self.kinds(), [])
        self.play(4, picture=solid(2, 2, 2))
        self.play(2)
        blank = self.monitor.events[0]
        self.assertEqual((blank.kind, blank.severity, blank.detail["certainty"]), ("blank_video", "info", SUSPECTED))
        self.assertLess(blank.confidence, 0.8)
        self.assertIn("dark scene", blank.message)

    def test_short_blips_are_ignored(self):
        self.play(3)
        self.play(1, picture=solid(0, 0, 0), peak=0)  # one second of black between programmes
        self.play(3)
        self.assertEqual(self.kinds(), [])

    def test_frozen_picture_is_suspected_and_escalates_only_when_prolonged(self):
        still = noisy(3)
        self.play(2)
        self.play(10, picture=still)
        frozen = self.monitor.events[0]
        self.assertEqual((frozen.kind, frozen.severity), ("frozen_video", "info"))
        self.play(30, picture=still)
        self.assertEqual(frozen.severity, "warning")
        self.assertIsNone(frozen.end)
        self.play(2)
        self.assertIsNotNone(frozen.end)
        self.assertIn("still image", frozen.message)

    def test_silence_needs_ten_seconds_and_clipping_is_immediate(self):
        self.play(2)
        self.play(6, peak=0)
        self.assertEqual(self.kinds(), [])
        self.play(6, peak=0)
        self.assertEqual(self.kinds(), ["audio_silence"])
        self.play(1, peak=32767)
        self.play(3)
        silence, clipping = self.monitor.events
        self.assertAlmostEqual(silence.start, 2.0, delta=0.2)
        self.assertEqual((clipping.kind, clipping.detail["certainty"]), ("audio_clipping", PROVEN))
        self.assertAlmostEqual(clipping.end - clipping.start, 1.0, delta=0.2)

    def test_occasional_repeated_frame_is_not_a_frozen_picture(self):
        # One duplicated frame every half second for a minute: motion, not a freeze.
        for index in range(750):
            self.now += FRAME
            self.monitor.video_frame(self.now, analyse_frame(noisy(index - (index % 6 == 0)), W, H))
        self.assertEqual(self.kinds(), [])

    def test_no_preview_frames_proves_nothing(self):
        # The viewer may stall or drop frames; only master packets can prove loss.
        self.play(3)
        self.now += 20
        self.play(3)
        self.assertEqual(self.kinds(), [])


class MasterProgress(unittest.TestCase):
    def run_capture(self, video_gap=None, audio_gap=None):
        """One sample per 0.5 s; a track's packets stop inside its gap (start, end)."""
        monitor = SignalMonitor()
        video = audio = 0.0
        for step in range(1, 61):
            now = step * 0.5
            if not (video_gap and video_gap[0] <= now < video_gap[1]):
                video = now
            if not (audio_gap and audio_gap[0] <= now < audio_gap[1]):
                audio = now
            monitor.master_progress(now, video, audio)
        return monitor

    def test_steady_writing_is_quiet(self):
        self.assertEqual(self.run_capture().events, [])

    def test_stalled_master_is_proven_and_recovery_is_recorded(self):
        (event,) = self.run_capture(video_gap=(10, 16), audio_gap=(10, 16)).events
        self.assertEqual((event.kind, event.severity, event.detail["certainty"]), ("write_stall", "severe", PROVEN))
        self.assertAlmostEqual(event.start, 9.5, delta=0.01)  # the last moment packets arrived
        self.assertAlmostEqual(event.end, 16.0, delta=0.01)

    def test_video_only_and_audio_only_loss(self):
        (event,) = self.run_capture(video_gap=(10, 16)).events
        self.assertEqual(event.kind, "missing_frames")
        (event,) = self.run_capture(audio_gap=(10, 16)).events
        self.assertEqual(event.kind, "audio_missing")

    def test_sub_threshold_hiccup_is_ignored(self):
        self.assertEqual(self.run_capture(video_gap=(10, 11.5), audio_gap=(10, 11.5)).events, [])

    def test_stall_still_open_at_stop_is_kept_open(self):
        monitor = self.run_capture(video_gap=(25, 99), audio_gap=(25, 99))
        saved = monitor.finish(30.0)
        self.assertIsNone(saved["events"][0]["end"])
        self.assertTrue(saved["events"][0]["detail"]["ongoing_at_stop"])


class SavedEvents(unittest.TestCase):
    def test_file_format_shared_with_the_timeline(self):
        monitor = SignalMonitor()
        monitor.point_event(12.5, "timestamp_discontinuity", detail={"gap_seconds": 0.08})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "evidence" / "signal-events.json"
            monitor.save(path)
            saved = json.loads(path.read_text())
        self.assertEqual((saved["schema"], saved["schema_version"]), ("capture.signal-events", 1))
        (event,) = saved["events"]
        self.assertEqual(
            set(event), {"id", "kind", "start", "end", "severity", "source", "confidence", "message", "detail"}
        )
        self.assertEqual((event["start"], event["end"]), (12.5, 12.5))


@unittest.skipUnless(faults.HAVE_FFMPEG, "FFmpeg is required")
class RealPictures(unittest.TestCase):
    def test_generated_programme_blue_screen_and_recovery(self):
        """Frames rendered by FFmpeg in the preview's own format: programme, 6 s of blue, programme."""
        graph = (
            "testsrc2=size=320x240:rate=25:duration=4[a];color=c=0x1010c8:size=320x240:rate=25:duration=6[b];"
            "testsrc2=size=320x240:rate=25:duration=4[c];[a][b][c]concat=n=3,fps=12.5,format=rgb24"
        )
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", graph, "-f", "rawvideo", "-"],
            capture_output=True,
            check=True,
            timeout=120,
        ).stdout
        size = W * H * 3
        monitor = SignalMonitor()
        for index in range(len(raw) // size):
            monitor.video_frame(index * FRAME, analyse_frame(raw[index * size : (index + 1) * size], W, H))
        (event,) = monitor.events
        self.assertEqual(event.kind, "blue_screen")
        self.assertAlmostEqual(event.start, 4.0, delta=0.2)
        self.assertAlmostEqual(event.end, 10.0, delta=0.2)


class Health(unittest.TestCase):
    def feed(self, tracker, seconds, drop=(), start=0.0):
        """PAL video and 1024-sample audio packets, as the master observer reports them."""
        frames = round(seconds * 25)
        for frame in range(frames):
            if frame not in drop:
                tracker.packet(0, start + frame / 25, 1 / 25, 20000, observed_at=start + frame / 25)
        for packet in range(round(seconds * 48000 / 1024)):
            tracker.packet(1, start + packet * 1024 / 48000, 1024 / 48000, 4096)

    def test_clean_recording(self):
        tracker = HealthTracker()
        self.feed(tracker, 10)
        tracker.levels(3000, 16384)
        snapshot = tracker.snapshot(10.0, master_bytes=32_000_000)
        self.assertEqual(
            (snapshot.video_frames, snapshot.missing_frames, snapshot.timestamp_discontinuities), (250, 0, 0)
        )
        self.assertAlmostEqual(snapshot.frames_per_second, 25.0, places=3)
        self.assertEqual(snapshot.audio_sample_pairs, round(10 * 48000 / 1024) * 1024)
        self.assertAlmostEqual(snapshot.audio_clock_deviation_seconds, 0.0, places=6)
        self.assertEqual(snapshot.right_peak_dbfs, -6.0)
        self.assertFalse(snapshot.clipping or snapshot.silent)
        self.assertLess(snapshot.seconds_since_last_write, 0.1)

    def test_dropped_frames_are_counted_from_timestamps(self):
        tracker = HealthTracker()
        self.feed(tracker, 10, drop={100, 101, 102, 180})
        snapshot = tracker.snapshot(10.0)
        self.assertEqual((snapshot.missing_frames, snapshot.timestamp_discontinuities), (4, 2))
        self.assertEqual(snapshot.video_frames, 246)
        self.assertEqual([stream for stream, _, _ in tracker.new_discontinuities], [0, 0])

    def test_repeats_are_reported_separately_from_missing_frames(self):
        tracker, monitor = HealthTracker(), SignalMonitor()
        self.feed(tracker, 10)
        still = analyse_frame(noisy(5), W, H)
        for step in range(100):
            monitor.video_frame(step * FRAME, still)
        snapshot = tracker.snapshot(10.0, signal=monitor)
        self.assertEqual((snapshot.missing_frames, snapshot.suspected_repeats), (0, 1))
        self.assertEqual(snapshot.active_signal_events[0]["certainty"], SUSPECTED)

    def test_audio_clock_deviation_and_offset_change(self):
        tracker = HealthTracker()
        for frame in range(250):
            tracker.packet(0, frame / 25, 1 / 25, 20000)
        for packet in range(468):  # audio stamps run 0.1% fast against its own sample count
            tracker.packet(1, 0.12 + packet * 1024 / 48000 * 1.001, 1024 / 48000 * 1.001, 4096)
        snapshot = tracker.snapshot(10.0)
        self.assertAlmostEqual(snapshot.audio_clock_deviation_seconds, 468 * 1024 / 48000 * 0.001, places=6)
        self.assertEqual(snapshot.timestamp_discontinuities, 0)
        self.assertAlmostEqual(
            snapshot.audio_video_offset_change_seconds, 0.12 + 468 * 1024 / 48000 * 1.001 - 10.0 - 0.12, places=6
        )

    def test_write_rate_levels_and_stale_writes(self):
        tracker = HealthTracker()
        self.feed(tracker, 4)
        for second in range(5):
            snapshot = tracker.snapshot(float(second), master_bytes=second * 3_200_000)
        self.assertAlmostEqual(snapshot.write_bytes_per_second, 3_200_000)
        tracker.levels(32767, 0)
        late = tracker.snapshot(9.0, master_bytes=4 * 3_200_000)
        self.assertTrue(late.clipping)
        self.assertGreater(late.seconds_since_last_write, 5)
        self.assertIsNone(late.right_peak_dbfs)
        json.dumps(late.as_dict())


if __name__ == "__main__":
    unittest.main()
