"""An unplugged capture device does not fail a sound master; real damage still does.

The log lines are the ones FFmpeg printed when the USB-Live2 was unplugged on the hardware
(2026-12-22): the video ioctl failing, an ALSA xrun, then the ALSA read error. The other
evidence is made up; these tests do not re-verify the hardware.
"""

import copy
import json
import shutil
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest import mock

import faults  # noqa: F401 - puts src on the path

from capture.metadata.session import integrity_state_from_report, recording_state_from_report
from capture.metadata.states import IntegrityState, RecordingState
from capture.verification.device_loss import explain_device_loss, track_gaps

UNPLUG_LOG = [
    "[video4linux2,v4l2 @ 0x55d] ioctl(VIDIOC_DQBUF): No such device",
    "[in#0/video4linux2 @ 0x55d] Error during demuxing: No such device",
    "[alsa @ 0x55e] ALSA buffer xrun.",
    "[alsa @ 0x55e] ALSA read error: No such device",
]
EXIT = "Capture exited unexpectedly with status 0."
LOG = "Capture reported input/timestamp errors; inspect capture.log."
LAG = "Captured video ended 0.812s before the stop request; maximum allowed lag is 0.500s."
DISCONTINUITY = "Captured input has timestamp discontinuities; inspect the master timing report."
CLOCK = "Audio/video clock span errors differ by more than 100 ms; review drift."
SECONDS = 18


def video(gaps=()):
    """Video framehash records (pts, dts, duration, size); ``gaps`` is ``(at_seconds, milliseconds)``."""
    pending = sorted(gaps)
    pts = Fraction(0)
    records = []
    while pts < SECONDS:
        if pending and pts >= Fraction(str(pending[0][0])):
            pts += Fraction(pending.pop(0)[1], 1000)
        records.append((pts, pts, Fraction(1, 25), 829440))
        pts += Fraction(1, 25)
    return records


def audio(gaps=()):
    pending = sorted(gaps)
    pts = Fraction(0)
    records = []
    while pts < SECONDS:
        if pending and pts >= Fraction(str(pending[0][0])):
            pts += Fraction(pending.pop(0)[1], 1000)
        records.append((pts, pts, Fraction(1024, 48000), 4096))
        pts += Fraction(1024, 48000)
    return records


class Case(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="capture-unplug-"))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        (self.folder / "source.framehash").write_text("stand-in; read through the fake reader below\n")
        self.write_log(["[matroska @ 0x1] Starting new cluster", *UNPLUG_LOG])
        self.tracks = {0: video(), 1: audio()}

    def write_log(self, lines):
        (self.folder / "capture.log").write_text("\n".join(lines) + "\n")

    def hashes(self, path, stream):
        assert path == self.folder / "source.framehash"
        return iter(self.tracks[stream])

    def report(self, errors=(EXIT, LAG, LOG), video_gaps=0, audio_gaps=0, relative=0.0005):
        return {
            "errors": list(errors),
            "clean_exit": False,
            "duration_completed": False,
            "automatic_checks": "fail",
            "stop": {"reason": "capture finished", "signal_sent_at": None, "terminated": False, "killed": False},
            "capture_warnings": [UNPLUG_LOG[2]],
            "master": {
                "video": {"discontinuities": video_gaps, "first_pts": 0.0, "end_pts": float(SECONDS)},
                "audio": {"discontinuities": audio_gaps, "first_pts": 0.0, "end_pts": float(SECONDS)},
                "relative_clock_span_error_seconds": relative,
                "relative_clock_span_allowed_seconds": 0.1,
            },
        }

    def explain(self, report):
        return explain_device_loss(self.folder, report, self.hashes)

    def assert_still_failed(self, report, why):
        before = copy.deepcopy(report)
        result = self.explain(report)
        note = result.pop("device_loss")
        self.assertEqual(result, before)  # nothing but the note was added
        self.assertFalse(note["explained"])
        self.assertIn(why, note["why_not"])
        self.assertIs(integrity_state_from_report(result), IntegrityState.FAILED)


class Unplugged(Case):
    def test_sound_master_passes_and_the_recording_stays_interrupted(self):
        report = self.explain(self.report())
        self.assertEqual(report["errors"], [])
        self.assertIs(integrity_state_from_report(report), IntegrityState.PASSED)
        self.assertIs(recording_state_from_report(report, 0), RecordingState.INTERRUPTED)
        self.assertEqual(report["automatic_checks"], "incomplete")  # never a plain pass
        loss = report["device_loss"]
        self.assertTrue(loss["explained"])
        self.assertEqual(loss["set_aside_errors"], [EXIT, LAG, LOG])  # kept, not thrown away
        self.assertIn("No such device", loss["log_lines"][0])
        json.dumps(report)

    def test_master_that_stopped_growing_and_a_cut_off_preview_picture_are_part_of_the_loss(self):
        errors = ("Master packets stopped advancing on disk.", "Preview ended with an incomplete RGB frame.", LOG)
        self.assertIs(integrity_state_from_report(self.explain(self.report(errors))), IntegrityState.PASSED)

    def test_gap_in_the_last_moments_is_part_of_the_loss(self):
        self.tracks[0] = video([(17.5, 80)])
        self.tracks[1] = audio([(17.6, 30)])
        report = self.report((EXIT, LOG, DISCONTINUITY), video_gaps=1, audio_gaps=1, relative=-0.05)
        result = self.explain(report)
        self.assertIs(integrity_state_from_report(result), IntegrityState.PASSED)
        self.assertEqual(len(result["device_loss"]["gaps_at_end"]["video"]), 1)
        self.assertAlmostEqual(result["device_loss"]["clock_error_left_over_seconds"], 0.0, places=3)

    def test_report_without_errors_is_left_alone(self):
        report = self.report(errors=())
        self.assertNotIn("device_loss", self.explain(report))

    def test_recording_whose_device_was_not_lost_is_left_exactly_as_it_was(self):
        self.write_log(["[alsa @ 0x55e] ALSA buffer xrun."])
        report = self.report()
        before = copy.deepcopy(report)
        self.assertEqual(self.explain(report), before)
        self.assertIs(integrity_state_from_report(report), IntegrityState.FAILED)


class RealDamageStillFails(Case):
    def test_master_that_differs_from_what_the_device_delivered(self):
        report = self.report((EXIT, LOG, "Master video decoded content differs from captured input at packet 212."))
        self.assert_still_failed(report, "does not explain")

    def test_master_that_could_not_be_decoded(self):
        report = self.report((EXIT, LOG, "Command '['ffmpeg', ...]' returned non-zero exit status 1."))
        del report["master"]
        self.assert_still_failed(report, "could not be decoded")

    def test_master_with_no_audit_result_is_never_called_sound(self):
        report = self.report()
        del report["master"]
        self.assert_still_failed(report, "could not be decoded")

    def test_sound_dropout_logged_before_the_device_was_lost(self):
        self.write_log(["[alsa @ 0x55e] ALSA buffer xrun.", "[matroska @ 0x1] cluster", *UNPLUG_LOG])
        self.assert_still_failed(self.report(), "before the device was lost")

    def test_gap_in_the_middle_of_the_recording(self):
        self.tracks[0] = video([(6.0, 80)])
        self.assert_still_failed(self.report((EXIT, LOG, DISCONTINUITY), video_gaps=1), "not at the end")

    def test_gap_at_the_end_alongside_one_in_the_middle(self):
        self.tracks[1] = audio([(6.0, 30), (17.6, 30)])
        self.assert_still_failed(self.report((EXIT, LOG, DISCONTINUITY), audio_gaps=2), "not at the end")

    def test_gaps_that_do_not_match_the_checks_own_count(self):
        self.tracks[0] = video([(17.5, 80)])
        self.assert_still_failed(self.report((EXIT, DISCONTINUITY), video_gaps=3), "do not match")

    def test_clock_error_with_no_gap_to_account_for_it(self):
        self.assert_still_failed(self.report((EXIT, CLOCK), relative=0.3), "without any gap")

    def test_clock_error_larger_than_the_final_gap(self):
        self.tracks[0] = video([(17.5, 80)])
        report = self.report((EXIT, DISCONTINUITY, CLOCK), video_gaps=1, relative=-0.4)
        self.assert_still_failed(report, "clock error remains")

    def test_sound_that_drifted_from_the_device_clock(self):
        report = self.report((EXIT, "Master audio is 45 ms off the device timestamps; maximum allowed is 20 ms."))
        self.assert_still_failed(report, "does not explain")

    def test_observer_failure(self):
        self.assert_still_failed(self.report((EXIT, "Master packet observer exited 1.")), "does not explain")


class Gaps(Case):
    def test_gaps_follow_the_engines_rule_for_each_track(self):
        self.tracks[0] = video([(3.0, 15), (9.0, 40)])  # 15 ms is inside half a frame
        self.tracks[1] = audio([(3.0, 4), (9.0, 8)])  # 4 ms is inside the 5 ms allowance
        video_gaps, end = track_gaps(self.folder / "source.framehash", self.hashes, 0)
        audio_gaps, _ = track_gaps(self.folder / "source.framehash", self.hashes, 1)
        self.assertEqual([round(gap["gap_seconds"], 3) for gap in video_gaps], [0.04])
        self.assertEqual([round(gap["gap_seconds"], 3) for gap in audio_gaps], [0.008])
        self.assertGreater(end, SECONDS)


class Wiring(Case):
    """``verify_session`` applies the explanation to the engine's result and stores the outcome."""

    def check(self, extra_errors=()):
        from capture.engine import hardware_capture
        from capture.metadata.session import load_session
        from capture.recording import lifecycle
        from capture.verification import session as verification

        (self.folder / "session.json").write_text(json.dumps({"wallclock_origin": 1.0, "arguments": {}}))
        (self.folder / "master.mkv").write_bytes(b"stand-in")
        recorded = self.report((EXIT,))
        recorded = {key: recorded[key] for key in ("errors", "clean_exit", "stop")} | {"capture_seconds": 18.0}
        (self.folder / "report.json").write_text(json.dumps(recorded))
        lifecycle.recording_finished(self.folder, recorded, 0)  # as the recorder does when it stops
        checked = self.report((LAG, LOG, *extra_errors))

        def validate(args, origin, report):
            report["master"] = checked["master"]
            report["errors"] += checked["errors"]
            report["automatic_checks"] = "fail"
            report["duration_completed"] = True

        with (
            mock.patch.object(hardware_capture, "validate_session", validate),
            mock.patch.object(hardware_capture, "hashes", self.hashes),
            mock.patch.object(verification.preservation, "capture_checked", lambda *_: []),
        ):
            verification.verify_session(self.folder)
        return json.loads((self.folder / "report.json").read_text()), load_session(self.folder).state

    def test_unplugged_recording_is_stored_as_interrupted_with_a_verified_master(self):
        report, state = self.check()
        self.assertTrue(report["device_loss"]["explained"])
        self.assertEqual(report["errors"], [])
        self.assertEqual((state.recording, state.integrity), (RecordingState.INTERRUPTED, IntegrityState.PASSED))

    def test_damaged_master_is_stored_as_failed_with_the_reason(self):
        report, state = self.check(["Master audio decoded content differs from captured input at packet 9."])
        self.assertIs(state.integrity, IntegrityState.FAILED)
        self.assertEqual(len(report["errors"]), 4)
        self.assertIn("does not explain", report["device_loss"]["why_not"])


if __name__ == "__main__":
    unittest.main()
