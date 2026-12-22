"""A lost picture signal gets its own outcome; anything unexplained still fails.

The numbers mirror the hardware test of 2026-12-22 (composite lead pulled and put back
twice on the USB-Live2): gaps of +64 ms, -24 ms and +40 to +48 ms, seven in all, a video
clock error of 0.206 s, sound intact. These tests use made-up evidence files; they do not
re-verify the hardware.
"""

import copy
import json
import shutil
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from capture.metadata.session import integrity_state_from_report, signal_state_from_report
from capture.metadata.states import IntegrityState, SignalQualityState
from capture.verification.signal_loss import VERDICT, explain_signal_loss, video_gaps

# (seconds into the recording, gap in milliseconds): loss and return of sync, twice.
GAPS = [(32.430, 64), (32.446, -24), (48.487, 40), (64.512, 64), (64.528, -24), (77.832, 48), (77.848, -24)]
EVENTS = [
    {"id": "blue_screen-1", "kind": "blue_screen", "start": 32.999, "end": 48.376, "severity": "warning"},
    {"id": "frozen_video-2", "kind": "frozen_video", "start": 10.0, "end": 12.0, "severity": "info"},
    {"id": "blue_screen-3", "kind": "blue_screen", "start": 64.765, "end": 77.678, "severity": "warning"},
]
FIRST = Fraction(645, 1000)  # the master's video starts here on the capture clock
DRIFT_PER_FRAME = Fraction(1, 12500)  # with no signal the device free-runs 0.2% slow: 80 microseconds a frame
DISCONTINUITY = "Captured input has timestamp discontinuities; inspect the master timing report."
CLOCK = "Audio/video clock span errors differ by more than 100 ms; review drift."


def frames(gaps, seconds=90, drift_in=()):
    """Video framehash records (pts, dts, duration, size): each gap lands on the frame nearest its time,
    and inside ``drift_in`` intervals every frame is a little late."""
    pending = sorted(gaps)
    pts = FIRST
    records = []
    while pts - FIRST < seconds:
        if pending and float(pts) >= pending[0][0] - 0.045:  # one gap a frame, as on the device
            pts += Fraction(pending.pop(0)[1], 1000)
        if any(start <= pts <= end for start, end in drift_in):
            pts += DRIFT_PER_FRAME
        records.append((pts, pts, Fraction(1, 25), 829440))
        pts += Fraction(1, 25)
    return records


class Case(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="capture-loss-"))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        (self.folder / "evidence").mkdir()
        (self.folder / "source.framehash").write_text("stand-in; read through the fake reader below\n")
        self.write_events(EVENTS)
        self.records = frames(GAPS, drift_in=[(33.0, 48.3), (64.8, 77.6)])

    def write_events(self, events):
        (self.folder / "evidence" / "signal-events.json").write_text(
            json.dumps({"schema": "capture.signal-events", "schema_version": 1, "events": events})
        )

    def hashes(self, path, stream):
        assert stream == 0 and path == self.folder / "source.framehash"
        return iter(self.records)

    def report(self, gaps=GAPS, errors=(DISCONTINUITY, CLOCK), audio_error=0.0006):
        records = self.records
        net = float(records[-1][0] + records[-1][2] - records[0][0] - Fraction(len(records), 25))
        return {
            "errors": list(errors),
            "clean_exit": True,
            "duration_completed": True,
            "automatic_checks": "fail",
            "master": {
                "video": {"discontinuities": len(gaps), "first_pts": float(FIRST), "end_pts": float(FIRST) + 90 + net,
                          "clock_span_error_seconds": net},
                "audio": {"discontinuities": 0, "clock_span_error_seconds": audio_error},
                "relative_clock_span_error_seconds": audio_error - net,
                "relative_clock_span_allowed_seconds": 0.1,
            },
        }  # fmt: skip

    def explain(self, report):
        return explain_signal_loss(self.folder, report, self.hashes)

    def assert_untouched(self, report, why):
        before = copy.deepcopy(report)
        result = self.explain(report)
        note = result.pop("signal_loss")
        self.assertEqual(result, before)  # errors and verdict exactly as the engine wrote them
        self.assertFalse(note["explained"])
        self.assertIn(why, note["why_not"])
        self.assertIs(integrity_state_from_report(result), IntegrityState.FAILED)


class Explained(Case):
    def test_gaps_inside_noted_losses_become_a_signal_loss_outcome_not_a_pass(self):
        report = self.explain(self.report())
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["automatic_checks"], VERDICT)
        self.assertNotEqual(report["automatic_checks"], "pass")
        loss = report["signal_loss"]
        self.assertTrue(loss["explained"])
        self.assertEqual(loss["losses"], [{"start": 32.999, "end": 48.376}, {"start": 64.765, "end": 77.678}])
        self.assertEqual(len(loss["gaps"]), 7)
        self.assertEqual({gap["event"] for gap in loss["gaps"]}, {"blue_screen-1", "blue_screen-3"})
        self.assertAlmostEqual(loss["video_seconds_missing"], 0.216, places=3)
        self.assertAlmostEqual(sum(gap["gap_seconds"] for gap in loss["gaps"]), 0.144, places=3)  # negatives count
        self.assertGreater(loss["drift_while_lost_seconds"], 0.04)  # the device's free-running, taken out too
        self.assertEqual(loss["set_aside_errors"], [DISCONTINUITY, CLOCK])  # kept on record, not thrown away
        self.assertLess(loss["clock_error_left_over_seconds"], 0.01)
        # The master is intact; the signal quality carries the bad news.
        self.assertIs(integrity_state_from_report(report), IntegrityState.PASSED)
        self.assertIs(signal_state_from_report(report), SignalQualityState.SEVERE)

    def test_discontinuity_error_alone_is_handled_the_same_way(self):
        gaps = [(33.2, 40), (48.6, -24)]
        self.records = frames(gaps)
        report = self.explain(self.report(gaps, errors=(DISCONTINUITY,)))
        self.assertTrue(report["signal_loss"]["explained"])
        self.assertEqual(report["signal_loss"]["losses"], [{"start": 32.999, "end": 48.376}])

    def test_a_loss_still_going_on_at_the_stop_reaches_the_end_of_the_recording(self):
        gaps = [(70.0, 64), (85.0, 48)]
        self.records = frames(gaps)
        self.write_events([{"id": "blue_screen-1", "kind": "blue_screen", "start": 69.5, "end": None}])
        report = self.explain(self.report(gaps))
        self.assertTrue(report["signal_loss"]["explained"])
        self.assertAlmostEqual(report["signal_loss"]["losses"][0]["end"], 90.757, delta=0.01)  # the end of the video

    def test_an_early_stop_with_signal_loss_stays_incomplete(self):
        report = self.report()
        report["duration_completed"] = False
        self.assertEqual(self.explain(report)["automatic_checks"], "incomplete")

    def test_gap_times_are_on_the_capture_clock_and_negative_gaps_are_kept(self):
        found, drift = video_gaps(self.folder / "source.framehash", self.hashes)
        self.assertEqual(len(found), 7)
        self.assertEqual(drift, 0.0)  # no windows given
        self.assertAlmostEqual(found[0]["at_seconds"], 32.430, delta=0.045)
        self.assertAlmostEqual(found[0]["gap_seconds"], 0.064, places=6)
        self.assertAlmostEqual(found[1]["gap_seconds"], -0.024, places=6)
        self.assertAlmostEqual(found[1]["at_seconds"] - found[0]["at_seconds"], 0.016, places=6)

    def test_gap_just_before_the_event_and_just_after_it_are_accepted_as_on_the_hardware(self):
        report = self.explain(self.report())
        first, last = report["signal_loss"]["gaps"][0], report["signal_loss"]["gaps"][-1]
        self.assertLess(first["at_seconds"], 32.999)  # about 0.6 s before the blue screen was seen
        self.assertGreater(last["at_seconds"], 77.678)  # just after it ended
        self.assertEqual((first["event"], last["event"]), ("blue_screen-1", "blue_screen-3"))

    def test_long_loss_with_the_device_free_running_is_still_explained(self):
        # Five minutes without a signal: the device's own drift alone would exceed the 100 ms allowance.
        gaps = [(40.0, 64), (340.1, 48)]
        self.records = frames(gaps, seconds=400, drift_in=[(40.5, 340.0)])
        self.write_events([{"id": "blue_screen-1", "kind": "blue_screen", "start": 40.4, "end": 340.0}])
        report = self.report(gaps)
        self.assertGreater(abs(report["master"]["relative_clock_span_error_seconds"]), 0.6)
        result = self.explain(report)
        self.assertTrue(result["signal_loss"]["explained"], result["signal_loss"])
        self.assertLess(result["signal_loss"]["clock_error_left_over_seconds"], 0.01)

    def test_the_same_drift_outside_any_loss_is_not_excused(self):
        gaps = [(40.0, 64), (60.1, 48)]
        self.records = frames(gaps, seconds=400, drift_in=[(100.0, 400.0)])
        self.write_events([{"id": "blue_screen-1", "kind": "blue_screen", "start": 40.4, "end": 60.0}])
        before = self.report(gaps)
        result = self.explain(copy.deepcopy(before))
        self.assertFalse(result["signal_loss"]["explained"])
        self.assertIn("clock error remains", result["signal_loss"]["why_not"])
        self.assertEqual(result["errors"], before["errors"])


class StillAFailure(Case):
    def test_a_gap_away_from_any_noted_loss(self):
        gaps = [*GAPS, (20.0, 80)]  # nothing was noted at 20 s
        self.records = frames(gaps)
        self.assert_untouched(self.report(gaps), "not near any noted loss")

    def test_gaps_in_the_sound(self):
        report = self.report()
        report["master"]["audio"]["discontinuities"] = 1
        self.assert_untouched(report, "sound has gaps")

    def test_any_other_error_beside_the_timing_ones(self):
        report = self.report(errors=(DISCONTINUITY, CLOCK, "Master video decoded content differs at packet 12."))
        self.assert_untouched(report, "other errors")

    def test_clock_error_that_the_gaps_do_not_account_for(self):
        self.assert_untouched(self.report(audio_error=0.35), "clock error remains")

    def test_no_signal_events_were_saved(self):
        (self.folder / "evidence" / "signal-events.json").unlink()
        self.assert_untouched(self.report(), "no signal events")

    def test_only_suspected_stillness_is_not_a_loss_of_signal(self):
        self.write_events([{"id": "frozen_video-1", "kind": "frozen_video", "start": 30.0, "end": 80.0}])
        self.assert_untouched(self.report(), "not near any noted loss")

    def test_count_that_disagrees_with_the_engine(self):
        report = self.report()
        report["master"]["video"]["discontinuities"] = 9
        self.assert_untouched(report, "do not match")

    def test_reports_without_timing_errors_are_left_alone(self):
        clean = {"errors": [], "automatic_checks": "pass"}
        self.assertEqual(self.explain(dict(clean)), clean)
        other = {"errors": ["Master audio is 80 ms off the device timestamps."], "automatic_checks": "fail"}
        self.assertEqual(self.explain(dict(other)), other)


if __name__ == "__main__":
    unittest.main()
