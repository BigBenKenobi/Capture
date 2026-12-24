import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import faults

from capture.recovery import (
    RecordingMarker,
    RecoveryRefused,
    container_state,
    inspect_session,
    interrupted_sessions,
    marker_status,
    recover_session,
    scan_library,
)
from capture.recovery.salvage import compare_with_audit, framehash_records


def setUpModule():
    """Build the slow fixtures once: a finished session and one whose FFmpeg was killed."""
    global ROOT, COMPLETE, CRASHED
    if not faults.HAVE_FFMPEG:
        raise unittest.SkipTest("FFmpeg is required for the recovery fixtures.")
    ROOT = tempfile.TemporaryDirectory()
    COMPLETE = faults.old(faults.complete_session(Path(ROOT.name) / "complete"))
    CRASHED = faults.old(faults.ffmpeg_crash(Path(ROOT.name) / "crashed"))


def tearDownModule():
    ROOT.cleanup()


def copy(session, target):
    import shutil

    return Path(shutil.copytree(session, target, copy_function=shutil.copy2))


class ContainerState(unittest.TestCase):
    def test_finalised_unfinalised_truncated_and_junk(self):
        self.assertEqual(container_state(COMPLETE / "master.mkv")["state"], "finalized")
        self.assertEqual(container_state(CRASHED / "master.mkv")["state"], "unfinalized")
        with tempfile.TemporaryDirectory() as folder:
            data = (COMPLETE / "master.mkv").read_bytes()
            for name, content, expected in (
                ("cut.mkv", data[: len(data) // 2], "truncated"),
                ("junk.mkv", b"not a video" * 10, "not_matroska"),
                ("empty.mkv", b"", "empty"),
            ):
                (Path(folder) / name).write_bytes(content)
                self.assertEqual(container_state(Path(folder) / name)["state"], expected)
            self.assertEqual(container_state(Path(folder) / "absent.mkv")["state"], "missing")

    def test_ffprobe_alone_cannot_tell(self):
        # The reason for the header check: ffprobe reports a duration for a master that was never finalised.
        duration = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "csv=p=0",
                str(CRASHED / "master.mkv"),
            ],
            text=True,
        )
        self.assertGreater(float(duration), 0)


class Scan(unittest.TestCase):
    def test_classifies_sessions_and_survives_damage(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            copy(COMPLETE, root / "a-complete")
            copy(CRASHED, root / "b-ffmpeg-crash")
            faults.corrupt_metadata(copy(COMPLETE, root / "c-damaged-metadata"))
            pending = copy(COMPLETE, root / "d-unverified")
            report = json.loads((pending / "report.json").read_text())
            del report["automatic_checks"]
            (pending / "report.json").write_text(json.dumps(report))
            lost = copy(COMPLETE, root / "d-recorder-lost")  # Capture killed; FFmpeg finished the file itself
            (lost / "report.json").unlink()
            (root / "not-a-session").mkdir()
            (root / "e-empty-session").mkdir()
            (root / "e-empty-session" / "session.json").write_text("{}")
            (root / "stray-file.txt").write_text("x")
            found = {Path(finding.path).name: finding for finding in scan_library(root)}
            self.assertEqual(
                sorted(found),
                [
                    "a-complete",
                    "b-ffmpeg-crash",
                    "c-damaged-metadata",
                    "d-recorder-lost",
                    "d-unverified",
                    "e-empty-session",
                ],
            )
            self.assertEqual((found["a-complete"].status, found["a-complete"].needs_recovery), ("complete", False))
            self.assertEqual(
                (found["b-ffmpeg-crash"].status, found["b-ffmpeg-crash"].needs_recovery), ("interrupted", True)
            )
            self.assertEqual(found["c-damaged-metadata"].metadata["session.json"], "damaged")
            self.assertEqual(found["c-damaged-metadata"].metadata["report.json"], "damaged")
            # A damaged report cannot vouch for the recording, but an intact master needs no salvage.
            self.assertEqual(
                (found["c-damaged-metadata"].status, found["c-damaged-metadata"].needs_recovery), ("interrupted", False)
            )
            self.assertEqual(found["d-unverified"].status, "verification_pending")
            # A whole master without a report is interrupted, needs no salvage, and can still be checked.
            lost = found["d-recorder-lost"]
            self.assertEqual((lost.status, lost.needs_recovery, lost.needs_check), ("interrupted", False, True))
            self.assertEqual(
                {name: finding.needs_check for name, finding in found.items()},
                {
                    "a-complete": False,
                    "b-ffmpeg-crash": False,
                    "c-damaged-metadata": False,
                    "d-recorder-lost": True,
                    "d-unverified": True,
                    "e-empty-session": False,
                },
            )
            self.assertEqual(found["e-empty-session"].status, "interrupted")
            self.assertEqual(
                [Path(f.path).name for f in interrupted_sessions(root)],
                ["b-ffmpeg-crash", "c-damaged-metadata", "d-recorder-lost", "e-empty-session"],
            )

    def test_missing_library_is_empty_not_an_error(self):
        self.assertEqual(scan_library("/nonexistent/library"), [])

    def test_report_states(self):
        with tempfile.TemporaryDirectory() as folder:
            session = copy(COMPLETE, Path(folder) / "s")
            report = json.loads((session / "report.json").read_text())
            (session / "report.json").write_text(
                json.dumps({**report, "duration_completed": False, "automatic_checks": "incomplete"})
            )
            early = inspect_session(session)
            self.assertEqual((early.status, early.recording_state), ("complete", "stopped_early"))
            (session / "report.json").write_text(json.dumps({**report, "clean_exit": False}))
            self.assertEqual(inspect_session(session).status, "interrupted")

    def test_recent_master_without_report_is_treated_as_active(self):
        with tempfile.TemporaryDirectory() as folder:
            session = copy(CRASHED, Path(folder) / "s")
            os.utime(session / "master.mkv")
            self.assertEqual(inspect_session(session).status, "active")
            self.assertEqual(inspect_session(session, now=time.time() + 60).status, "interrupted")


class Marker(unittest.TestCase):
    def test_live_marker_blocks_recovery_and_stale_marker_flags_interruption(self):
        with tempfile.TemporaryDirectory() as folder:
            session = copy(CRASHED, Path(folder) / "s")
            marker = RecordingMarker(session).create(app="test")
            self.assertEqual(marker_status(session)[0], "live")
            self.assertEqual(inspect_session(session).status, "active")
            with self.assertRaises(RecoveryRefused):
                recover_session(session)
            self.assertFalse((session / "recovery").exists())
            marker.clear()
            self.assertEqual(marker_status(session)[0], "absent")

    def test_marker_of_a_dead_process_is_stale(self):
        with tempfile.TemporaryDirectory() as folder:
            session = Path(folder) / "s"
            session.mkdir()
            code = (
                "import sys; sys.path.insert(0, sys.argv[1]);"
                "from capture.recovery import RecordingMarker; RecordingMarker(sys.argv[2]).create()"
            )
            subprocess.run([sys.executable, "-c", code, str(faults.SRC), str(session)], check=True)
            self.assertEqual(marker_status(session)[0], "stale")
            (session / "recording.marker.json").write_text("{broken")
            self.assertEqual(marker_status(session)[0], "damaged")

    def test_application_crash_is_discovered(self):
        with tempfile.TemporaryDirectory() as folder:
            session = faults.old(faults.application_crash(Path(folder) / "s"))
            finding = inspect_session(session)
            self.assertEqual((finding.status, finding.needs_recovery), ("interrupted", True))
            self.assertIn("the recorder process ended without closing the session", finding.problems)


class Recover(unittest.TestCase):
    def check_recovered(self, session, result):
        self.assertEqual(result["outcome"], "recovered", result["problems"])
        self.assertEqual(result["recording_state"], "recovered")
        self.assertFalse(result["clean_uninterrupted_capture"])
        self.assertNotEqual(result["integrity_state"], "passed")
        self.assertTrue(result["master_unchanged"])
        recovered = session / result["recovered_file"]
        self.assertEqual(container_state(recovered)["state"], "finalized")
        self.assertEqual(faults.sha256(recovered), result["recovered_sha256"])

    def test_ffmpeg_crash_is_salvaged_without_touching_the_master(self):
        with tempfile.TemporaryDirectory() as folder:
            session = copy(CRASHED, Path(folder) / "s")
            before = {path.name: faults.sha256(path) for path in session.iterdir()}
            result = recover_session(session, hash_master=True)
            self.check_recovered(session, result)
            self.assertEqual(result["master_before"]["sha256"], before["master.mkv"])
            for name, digest in before.items():  # Every original file is byte-identical.
                self.assertEqual(faults.sha256(session / name), digest, name)
            self.assertEqual(result["content_check"], "matches_input_audit")
            self.assertEqual(result["integrity_state"], "inconclusive")
            self.assertTrue(result["decode_clean"])
            self.assertGreater(result["survived_seconds"], 0.3)
            for track in ("video", "audio"):
                self.assertGreater(result["audit"][track]["matched_packets"], 5)
                self.assertIsNone(result["audit"][track]["first_mismatch"])
            self.assertTrue(any("report.json is missing" in line for line in result["unverifiable"]))
            finding = inspect_session(session)
            self.assertEqual(
                (finding.status, finding.recording_state, finding.needs_recovery, finding.recovery_attempts),
                ("interrupted", "recovered", False, 1),
            )

    def test_a_recovered_recording_can_be_converted_and_has_a_copy_to_play(self):
        from capture.conversion.command import ConversionError, probe_source
        from capture.recovery import recovered_copy

        with tempfile.TemporaryDirectory() as folder:
            session = copy(CRASHED, Path(folder) / "s")
            self.assertIsNone(recovered_copy(session))
            try:
                before = probe_source(session / "master.mkv").duration
            except ConversionError as error:  # Older FFmpeg reports no length at all for an unfinished file.
                self.assertIn("Recover interrupted recordings", str(error))
                before = None
            result = recover_session(session)
            self.assertEqual(recovered_copy(session), session / result["recovered_file"])
            after = probe_source(session / "master.mkv").duration
            self.assertGreater(after, 0.3)
            if before is None:
                self.assertAlmostEqual(after, result["survived_seconds"], delta=0.5)
            (session / result["recovered_file"]).unlink()
            self.assertIsNone(recovered_copy(session))

    def test_recovery_is_refused_before_writing_when_the_disk_is_too_full(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as folder:
            session = copy(CRASHED, Path(folder) / "s")
            usage = mock.Mock(free=10 * 1024 * 1024)
            with mock.patch("capture.recovery.salvage.shutil.disk_usage", return_value=usage):
                with self.assertRaises(RecoveryRefused) as refused:
                    recover_session(session)
            self.assertIn("Not enough free space", str(refused.exception))
            self.assertFalse((session / "recovery").exists(), "nothing was written")

    def test_survived_duration_is_close_to_the_moment_of_the_crash(self):
        # Evidence for the segmented-recording evaluation: flushed 100 ms clusters already
        # keep everything up to a fraction of a second before a hard kill.
        with tempfile.TemporaryDirectory() as folder:
            session = Path(folder) / "s"
            process = faults.start_recording(session)
            faults.wait_for_master(session)
            time.sleep(2)
            audited = sum(1 for _ in framehash_records(session / "source.framehash", 0))
            process.kill()
            process.wait()
            result = recover_session(session)
            self.check_recovered(session, result)
            self.assertGreaterEqual(result["survived"]["video"]["packets"], audited - 13)  # within ~0.5 s

    def test_power_cut_and_retries_keep_every_attempt(self):
        with tempfile.TemporaryDirectory() as folder:
            session = faults.power_cut(Path(folder) / "s", COMPLETE)
            self.assertEqual(inspect_session(session, now=time.time() + 60).master["state"], "truncated")
            master = faults.sha256(session / "master.mkv")
            first = recover_session(session)
            second = recover_session(session)
            self.check_recovered(session, first)
            self.check_recovered(session, second)
            self.assertEqual((first["attempt"], second["attempt"]), (1, 2))
            self.assertEqual(first["recovered_sha256"], faults.sha256(session / "recovery/attempt-001/recovered.mkv"))
            self.assertEqual(faults.sha256(session / "master.mkv"), master)
            history = json.loads((session / "reports/recovery-history.json").read_text())
            self.assertEqual([attempt["attempt"] for attempt in history["attempts"]], [1, 2])
            self.assertEqual(first["content_check"], "matches_input_audit")
            # The audit was cut earlier than the master, and the report says so.
            self.assertTrue(any("newer than the surviving input audit" in line for line in first["unverifiable"]))

    def test_missing_audit_is_reported_as_unverifiable(self):
        with tempfile.TemporaryDirectory() as folder:
            session = copy(CRASHED, Path(folder) / "s")
            (session / "source.framehash").unlink()
            result = recover_session(session)
            self.check_recovered(session, result)
            self.assertEqual(result["content_check"], "no_audit_evidence")
            self.assertTrue(any("source.framehash" in line for line in result["unverifiable"]))

    def test_content_that_differs_from_the_audit_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            session = copy(CRASHED, Path(folder) / "s")
            lines = (session / "source.framehash").read_text().splitlines(keepends=True)
            target = next(i for i, line in enumerate(lines) if line.startswith("0,") and i > 20)
            lines[target] = lines[target][:-9] + "deadbeef\n"
            (session / "source.framehash").write_text("".join(lines))
            result = recover_session(session)
            self.assertEqual((result["content_check"], result["integrity_state"]), ("mismatch", "failed"))
            self.assertIsNotNone(result["audit"]["video"]["first_mismatch"])

    def test_damaged_master_data_fails_the_crc_check(self):
        with tempfile.TemporaryDirectory() as folder:
            session = copy(CRASHED, Path(folder) / "s")
            data = bytearray((session / "master.mkv").read_bytes())
            middle = len(data) // 2
            data[middle : middle + 64] = bytes(64)
            (session / "master.mkv").write_bytes(data)
            result = recover_session(session)
            self.assertEqual(result["integrity_state"], "failed")
            self.assertFalse(result.get("decode_clean", False) and result["content_check"] == "matches_input_audit")

    def test_nothing_to_recover_and_damaged_history(self):
        with tempfile.TemporaryDirectory() as folder:
            session = Path(folder) / "s"
            (session / "reports").mkdir(parents=True)
            (session / "master.mkv").write_bytes(b"")
            (session / "reports/recovery-history.json").write_text("{broken")
            result = recover_session(session)
            self.assertEqual(result["outcome"], "failed")
            history = json.loads((session / "reports/recovery-history.json").read_text())
            self.assertEqual(len(history["attempts"]), 1)
            self.assertEqual((session / "reports/recovery-history.json.damaged-1").read_text(), "{broken")

    def test_command_line(self):
        with tempfile.TemporaryDirectory() as folder:
            copy(CRASHED, Path(folder) / "tape")
            run = subprocess.run(
                [sys.executable, "-m", "capture.recovery", folder, "--recover", "--json"],
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONPATH": str(faults.SRC)},
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(json.loads(run.stdout)[0]["recovery"]["outcome"], "recovered")


class AuditComparison(unittest.TestCase):
    def test_truncated_last_line_is_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            text = (COMPLETE / "source.framehash").read_text()
            cut = Path(folder) / "cut.framehash"
            cut.write_text(text[: len(text) - 30])
            whole = sum(1 for _ in framehash_records(COMPLETE / "source.framehash", 0))
            comparison = compare_with_audit(COMPLETE / "source.framehash", cut)
            total = comparison["video"]["matched_packets"] + comparison["video"]["audited_but_not_recovered_packets"]
            self.assertEqual(total, whole)
            self.assertIsNone(comparison["video"]["first_mismatch"])


if __name__ == "__main__":
    unittest.main()
