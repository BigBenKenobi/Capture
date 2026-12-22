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
GAPS = [(33.2, 64), (33.6, -24), (48.3, 48), (48.9, 40), (64.9, 40), (77.5, 46), (78.1, 40)]
EVENTS = [
    {"id": "blue_screen-1", "kind": "blue_screen", "start": 33.0, "end": 48.4, "severity": "warning"},
    {"id": "frozen_video-2", "kind": "frozen_video", "start": 10.0, "end": 12.0, "severity": "info"},
    {"id": "blue_screen-3", "kind": "blue_screen", "start": 64.8, "end": 77.7, "severity": "warning"},
]
DISCONTINUITY = "Captured input has timestamp discontinuities; inspect the master timing report."
CLOCK = "Audio/video clock span errors differ by more than 100 ms; review drift."


def frames(gaps, seconds=90):
    """Video framehash records (pts, dts, duration, size) with the given gaps."""
    pending = sorted(gaps)
    pts = Fraction(1, 2)  # the first frame is not at zero, as in a real capture
    start = pts
    records = []
    while pts - start < seconds:
        if pending and float(pts - start) >= pending[0][0]:
            pts += Fraction(pending.pop(0)[1], 1000)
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
        self.records = frames(GAPS)

    def write_events(self, events):
        (self.folder / "evidence" / "signal-events.json").write_text(
            json.dumps({"schema": "capture.signal-events", "schema_version": 1, "events": events})
        )

    def hashes(self, path, stream):
        assert stream == 0 and path == self.folder / "source.framehash"
        return iter(self.records)

    def report(self, gaps=GAPS, errors=(DISCONTINUITY, CLOCK), audio_error=0.0006):
        net = sum(gap for _, gap in gaps) / 1000
        return {
            "errors": list(errors),
            "clean_exit": True,
            "duration_completed": True,
            "automatic_checks": "fail",
            "master": {
                "video": {"discontinuities": len(gaps), "first_pts": 0.5, "end_pts": 90.5 + net,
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
        self.assertEqual(loss["losses"], [{"start": 33.0, "end": 48.4}, {"start": 64.8, "end": 77.7}])
        self.assertEqual(len(loss["gaps"]), 7)
        self.assertEqual({gap["event"] for gap in loss["gaps"]}, {"blue_screen-1", "blue_screen-3"})
        self.assertAlmostEqual(loss["video_seconds_missing"], 0.278, places=3)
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
        self.assertEqual(report["signal_loss"]["losses"], [{"start": 33.0, "end": 48.4}])

    def test_a_loss_still_going_on_at_the_stop_reaches_the_end_of_the_recording(self):
        gaps = [(70.0, 64), (85.0, 48)]
        self.records = frames(gaps)
        self.write_events([{"id": "blue_screen-1", "kind": "blue_screen", "start": 69.5, "end": None}])
        report = self.explain(self.report(gaps))
        self.assertTrue(report["signal_loss"]["explained"])
        self.assertAlmostEqual(report["signal_loss"]["losses"][0]["end"], 90.1, delta=0.2)

    def test_an_early_stop_with_signal_loss_stays_incomplete(self):
        report = self.report()
        report["duration_completed"] = False
        self.assertEqual(self.explain(report)["automatic_checks"], "incomplete")

    def test_gap_times_are_measured_from_the_first_frame(self):
        found = video_gaps(self.folder / "source.framehash", self.hashes)
        self.assertEqual(len(found), 7)
        self.assertAlmostEqual(found[0]["at_seconds"], 33.2 + 0.064, delta=0.05)
        self.assertAlmostEqual(found[1]["gap_seconds"], -0.024, places=6)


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
