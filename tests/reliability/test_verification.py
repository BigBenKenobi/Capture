"""The standalone post-capture check refuses sessions it cannot check, without changing them."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import faults

from capture.verification.session import CannotVerify, derived_files, verify_session


class Refusals(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="capture-verify-"))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.session = self.folder / "tape"
        self.session.mkdir()

    def write(self, name, value):
        (self.session / name).write_text(value if isinstance(value, str) else json.dumps(value))

    def test_missing_session_record(self):
        with self.assertRaisesRegex(CannotVerify, "session record"):
            verify_session(self.session)

    def test_interrupted_recording_has_no_report_and_is_sent_to_recovery(self):
        self.write("session.json", {"wallclock_origin": 1.0})
        self.write("master.mkv", "x")
        with self.assertRaisesRegex(CannotVerify, "use recovery"):
            verify_session(self.session)

    def test_a_recording_still_in_progress_is_not_checked(self):
        from capture.recovery.marker import RecordingMarker

        self.write("session.json", {"wallclock_origin": 1.0})
        self.write("master.mkv", "x")
        RecordingMarker(self.session).create()  # this process is alive, so the recorder counts as running
        with self.assertRaisesRegex(CannotVerify, "still in progress"):
            verify_session(self.session)

    def test_damaged_report(self):
        self.write("session.json", {"wallclock_origin": 1.0})
        self.write("report.json", "{ not json")
        with self.assertRaisesRegex(CannotVerify, "damaged"):
            verify_session(self.session)

    def test_missing_master(self):
        self.write("session.json", {"wallclock_origin": 1.0})
        self.write("report.json", {"errors": []})
        with self.assertRaisesRegex(CannotVerify, "no master"):
            verify_session(self.session)

    def test_missing_start_time(self):
        self.write("session.json", {})
        self.write("report.json", {"errors": []})
        self.write("master.mkv", "x")
        with self.assertRaisesRegex(CannotVerify, "start time"):
            verify_session(self.session)

    def test_a_finished_check_is_not_run_again_and_its_files_are_kept(self):
        self.write("session.json", {"wallclock_origin": 1.0})
        self.write("report.json", {"errors": [], "automatic_checks": "pass"})
        self.write("master.mkv", "x")
        for path in derived_files(self.session):
            path.write_text("evidence")
        self.assertEqual(verify_session(self.session)["automatic_checks"], "pass")
        self.assertTrue(all(path.read_text() == "evidence" for path in derived_files(self.session)))
        self.assertEqual((self.session / "master.mkv").read_text(), "x")

    def test_command_line_reports_why_it_could_not_run(self):
        result = subprocess.run(
            [sys.executable, "-m", "capture.verification", str(self.session)],
            capture_output=True,
            text=True,
            env={"PYTHONPATH": str(faults.SRC), "PATH": "/usr/bin:/bin"},
            timeout=60,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("session record", result.stderr)


if __name__ == "__main__":
    unittest.main()
