"""Archival checksums, verification history and verified backups. No hardware or FFmpeg needed."""

import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from capture import archive
from capture.archive import _io, backup, cli, history, manifest


def sha(data):
    return hashlib.sha256(data).hexdigest()


def flip_byte(path, offset=10):
    """Corrupt a file without changing its size, as a failing disk would."""
    data = bytearray(path.read_bytes())
    data[offset] ^= 0xFF
    path.write_bytes(data)


class ArchiveCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="capture-archive-test-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.session = self.root / "library" / "Tape-001"
        self.session.mkdir(parents=True)
        self.master = self.session / "master.mkv"
        self.master.write_bytes(os.urandom(300_000))
        (self.session / "source.framehash").write_text("0, 0, 0, 1, 829440, abc\n")
        (self.session / "packets.jsonl").write_text('{"observed_at": 0.1}\n')
        (self.session / "capture.log").write_text("ffmpeg log\n")
        (self.session / "tape.json").write_text('{"name": "Tape 001"}\n')
        (self.session / "report.json").write_text('{"automatic_checks": "pass"}\n')
        (self.session / "derivatives").mkdir()
        (self.session / "derivatives" / "viewing.mp4").write_bytes(b"viewing copy")
        self.backups = self.root / "backup-drive"
        self.backups.mkdir()

    def snapshot(self, folder):
        return {
            path.relative_to(folder).as_posix(): path.read_bytes()
            for path in sorted(folder.rglob("*"))
            if path.is_file()
        }


class ManifestTests(ArchiveCase):
    def test_generates_checksums_for_master_and_capture_evidence_only(self):
        result = archive.generate_manifest(self.session)
        self.assertEqual(set(result.added), {"master.mkv", "source.framehash", "packets.jsonl", "capture.log"})
        self.assertEqual(result.added["master.mkv"], sha(self.master.read_bytes()))
        self.assertEqual(archive.read_manifest(self.session), result.added)
        event = history.events(self.session, "generate")[0]
        self.assertEqual(
            event["files"][0],
            {"path": "master.mkv", "role": "master", "sha256": result.added["master.mkv"], "size": 300_000},
        )

    @unittest.skipUnless(shutil.which("sha256sum"), "sha256sum not installed")
    def test_manifest_is_checkable_with_sha256sum(self):
        (self.session / "master-part two.mkv").write_bytes(b"second part")
        archive.generate_manifest(self.session)
        run = subprocess.run(
            ["sha256sum", "--check", "--strict", "manifest.sha256"], cwd=self.session, capture_output=True, text=True
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_existing_checksums_are_never_recalculated(self):
        first = archive.generate_manifest(self.session).added
        flip_byte(self.master)
        (self.session / "master-part2.mkv").write_bytes(b"later part")
        second = archive.generate_manifest(self.session)
        self.assertEqual(list(second.added), ["master-part2.mkv"])
        self.assertEqual(archive.read_manifest(self.session)["master.mkv"], first["master.mkv"])
        self.assertFalse(archive.verify_session(self.session).passed)

    def test_requires_a_master(self):
        self.master.unlink()
        with self.assertRaises(archive.NoMasters):
            archive.generate_manifest(self.session)
        self.assertFalse((self.session / "manifest.sha256").exists())

    def test_refuses_a_master_that_is_still_being_written(self):
        real = os.fstat
        calls = []

        def growing(descriptor):
            stat = real(descriptor)
            calls.append(stat)
            if len(calls) % 2 == 0:
                return os.stat_result((*stat[:6], stat.st_size + 4096, *stat[7:]))
            return stat

        with patch.object(_io.os, "fstat", growing), self.assertRaises(archive.FileChanged):
            archive.generate_manifest(self.session)
        self.assertFalse((self.session / "manifest.sha256").exists())

    def test_round_trips_awkward_names_and_rejects_unsafe_ones(self):
        entries = {"master.mkv": "a" * 64, "evidence/odd\\name\nhere.txt": "b" * 64}
        self.assertEqual(manifest.parse_manifest(manifest.format_manifest(entries)), entries)
        for text in (
            f"{'a' * 64}  ../outside.mkv\n",
            f"{'a' * 64}  /etc/passwd\n",
            "not a checksum\n",
            f"{'a' * 64}  master.mkv\n{'b' * 64}  master.mkv\n",
        ):
            with self.assertRaises(archive.ManifestError):
                manifest.parse_manifest(text)

    def test_damaged_manifest_is_reported_not_trusted(self):
        (self.session / "manifest.sha256").write_text("garbage\n")
        with self.assertRaises(archive.ManifestError):
            archive.verify_session(self.session)
        with self.assertRaises(archive.ManifestError):
            archive.generate_manifest(self.session)


class VerifyTests(ArchiveCase):
    def setUp(self):
        super().setUp()
        archive.generate_manifest(self.session)

    def test_unchanged_session_passes_and_is_recorded(self):
        result = archive.verify_session(self.session)
        self.assertTrue(result.passed)
        self.assertTrue(result.history_recorded)
        event = archive.last_verification(self.session)
        self.assertEqual(
            (event["kind"], event["result"], event["mechanism"]), ("verify", "passed", "archival-checksum")
        )
        self.assertEqual(len(event["files"]), 4)

    def test_detects_modified_master(self):
        flip_byte(self.master)
        result = archive.verify_session(self.session)
        self.assertFalse(result.passed)
        (problem,) = result.problems
        self.assertEqual((problem.path, problem.role, problem.status), ("master.mkv", "master", "modified"))
        self.assertEqual(archive.last_verification(self.session)["result"], "failed")

    def test_detects_missing_and_unreadable_files(self):
        (self.session / "packets.jsonl").unlink()
        os.chmod(self.master, 0)
        self.addCleanup(os.chmod, self.master, 0o644)
        statuses = {item.path: item.status for item in archive.verify_session(self.session).files}
        self.assertEqual(statuses["packets.jsonl"], "missing")
        if os.geteuid() != 0:
            self.assertEqual(statuses["master.mkv"], "unreadable")

    def test_editing_tape_notes_is_not_a_failure(self):
        (self.session / "tape.json").write_text('{"name": "Renamed"}\n')
        (self.session / "report.json").write_text('{"automatic_checks": "pass", "rechecked": true}\n')
        self.assertTrue(archive.verify_session(self.session).passed)

    def test_reports_masters_that_have_no_checksum(self):
        (self.session / "master-part2.mkv").write_bytes(b"new part")
        result = archive.verify_session(self.session)
        self.assertTrue(result.passed)
        self.assertEqual(result.unlisted_masters, ["master-part2.mkv"])

    def test_history_keeps_every_check_in_order(self):
        archive.verify_session(self.session)
        flip_byte(self.master)
        archive.verify_session(self.session)
        results = [event["result"] for event in history.events(self.session, "verify")]
        self.assertEqual(results, ["passed", "failed"])

    def test_verification_does_not_modify_the_master(self):
        before = (self.master.read_bytes(), self.master.stat().st_mtime_ns)
        archive.verify_session(self.session)
        self.assertEqual((self.master.read_bytes(), self.master.stat().st_mtime_ns), before)

    def test_no_manifest_is_distinct_from_failure(self):
        (self.session / "manifest.sha256").unlink()
        with self.assertRaises(archive.ManifestMissing):
            archive.verify_session(self.session)

    def test_read_only_storage_still_reports_the_result(self):
        with patch.object(history, "atomic_write_bytes", side_effect=OSError(errno.EROFS, "read-only")):
            result = archive.verify_session(self.session)
        self.assertTrue(result.passed)
        self.assertFalse(result.history_recorded)

    def test_damaged_history_is_set_aside_and_other_mechanisms_survive(self):
        path = self.session / history.HISTORY_PATH
        document = json.loads(path.read_text())
        document["events"].append({"id": "x1", "mechanism": "content-audit", "result": "passed"})
        path.write_text(json.dumps(document))
        archive.verify_session(self.session)
        stored = json.loads(path.read_text())["events"]
        self.assertIn({"id": "x1", "mechanism": "content-audit", "result": "passed"}, stored)
        self.assertNotIn("content-audit", [event["mechanism"] for event in history.events(self.session)])

        path.write_text("{ truncated")
        archive.verify_session(self.session)
        kept = [item for item in path.parent.iterdir() if ".damaged-" in item.name]
        self.assertEqual([item.read_text() for item in kept], ["{ truncated"])
        self.assertEqual([event["kind"] for event in history.events(self.session)], ["history-reset", "verify"])

    def test_periodic_checks_become_due(self):
        self.assertTrue(archive.verification_due(self.session, 30))  # Never checked.
        archive.verify_session(self.session)
        self.assertFalse(archive.verification_due(self.session, 30))
        later = datetime.now(UTC) + timedelta(days=31)
        self.assertTrue(archive.verification_due(self.session, timedelta(days=30), now=later))
        flip_byte(self.master)
        archive.verify_session(self.session)
        self.assertTrue(archive.verification_due(self.session, 30))  # A failed check never satisfies it.

    def test_cancelling_stops_without_recording(self):
        with self.assertRaises(archive.Cancelled):
            archive.verify_session(self.session, cancelled=lambda: True)
        self.assertEqual(history.events(self.session, "verify"), [])

    def test_progress_reports_every_byte(self):
        seen = []
        archive.verify_session(self.session, on_bytes=seen.append)
        self.assertEqual(sum(seen), archive.total_bytes(self.session))

    def test_finds_sessions_in_a_library(self):
        (self.session.parent / "notes").mkdir()
        other = self.session.parent / "Tape-002"
        other.mkdir()
        (other / "master.mkv").write_bytes(b"x")
        self.assertEqual(archive.find_sessions(self.session.parent), [self.session, other])


class BackupTests(ArchiveCase):
    def setUp(self):
        super().setUp()
        archive.generate_manifest(self.session)
        self.copy = self.backups / "Tape-001"

    def test_backup_copies_and_independently_verifies(self):
        source_before = self.snapshot(self.session)
        result = archive.backup_session(self.session, self.backups)
        self.assertTrue(result.passed)
        self.assertEqual(result.copied[0], "master.mkv")
        self.assertEqual(self.copy.joinpath("master.mkv").read_bytes(), self.master.read_bytes())
        self.assertEqual(self.copy.joinpath("tape.json").read_text(), '{"name": "Tape 001"}\n')
        self.assertFalse(self.copy.joinpath("derivatives").exists())
        self.assertEqual(self.copy.joinpath("master.mkv").stat().st_mtime_ns, self.master.stat().st_mtime_ns)
        self.assertEqual([p.name for p in self.copy.rglob("*") if "partial" in p.name or ".tmp" in p.name], [])
        # The backup verifies on its own, from its own manifest.
        self.assertTrue(archive.verify_session(self.copy, record=False).passed)
        # The source was only read (apart from its history).
        after = self.snapshot(self.session)
        after.pop("reports/verification-history.json")
        source_before.pop("reports/verification-history.json")
        self.assertEqual(after, source_before)
        event = history.events(self.session, "backup")[-1]
        self.assertEqual((event["result"], event["destination"]), ("passed", str(self.copy.resolve())))
        self.assertEqual(archive.archive_state(self.session), "verified")
        self.assertEqual(history.events(self.copy, "backup")[-1]["id"], event["id"])

    def test_derivatives_are_copied_on_request(self):
        archive.backup_session(self.session, self.backups, include_reproducible=True)
        self.assertEqual(self.copy.joinpath("derivatives", "viewing.mp4").read_bytes(), b"viewing copy")

    def test_reports_insufficient_space_before_writing(self):
        usage = shutil.disk_usage(self.backups)
        with patch.object(backup.shutil, "disk_usage", return_value=usage._replace(free=100_000)):
            with self.assertRaises(archive.InsufficientSpace) as raised:
                archive.backup_session(self.session, self.backups)
        self.assertEqual(raised.exception.available, 100_000)
        self.assertGreater(raised.exception.required, 300_000)
        self.assertFalse(self.copy.exists())
        event = history.events(self.session, "backup")[-1]
        self.assertEqual((event["result"], event["reason"]), ("incomplete", "insufficient-space"))
        self.assertEqual(archive.archive_state(self.session), "backup_pending")

    def test_a_fat32_backup_drive_is_refused_before_writing_when_a_file_is_too_large(self):
        with patch.object(backup, "file_size_limit", return_value=1000):  # smaller than the test master
            with self.assertRaises(archive.BackupError) as raised:
                archive.backup_session(self.session, self.backups)
        self.assertIn("FAT32", str(raised.exception))
        self.assertIn("Nothing was copied", str(raised.exception))
        self.assertFalse(self.copy.exists())
        self.assertEqual(history.events(self.session, "backup")[-1]["result"], "incomplete")

    def test_reserve_is_not_demanded_when_nothing_needs_copying(self):
        archive.backup_session(self.session, self.backups)
        usage = shutil.disk_usage(self.backups)
        with patch.object(backup.shutil, "disk_usage", return_value=usage._replace(free=0)):
            self.assertTrue(archive.backup_session(self.session, self.backups).passed)

    def test_disk_filling_mid_copy_preserves_the_existing_backup(self):
        archive.backup_session(self.session, self.backups)
        good = self.snapshot(self.copy)
        (self.session / "master-part2.mkv").write_bytes(os.urandom(50_000))
        archive.generate_manifest(self.session)
        real = _io.hash_file

        def full(path, *args, sink=None, **kwargs):
            if sink is not None and Path(path).name == "master-part2.mkv":
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(path, *args, sink=sink, **kwargs)

        with patch.object(backup, "hash_file", full), self.assertRaises(archive.InsufficientSpace):
            archive.backup_session(self.session, self.backups)
        self.assertEqual(self.snapshot(self.copy), good)

    def test_missing_backup_drive_is_not_created(self):
        with self.assertRaises(archive.BackupError) as raised:
            archive.backup_session(self.session, self.root / "not-mounted")
        self.assertIn("not available", str(raised.exception))
        self.assertFalse((self.root / "not-mounted").exists())

    def test_corrupt_source_never_replaces_or_reaches_the_backup(self):
        archive.backup_session(self.session, self.backups)
        good = self.copy.joinpath("master.mkv").read_bytes()
        flip_byte(self.master)
        shutil.rmtree(self.copy / "reports")
        self.copy.joinpath("master.mkv").unlink()  # Force a fresh copy of the master.
        self.copy.joinpath("master.mkv").write_bytes(good[:1000])  # Truncated, so a copy is wanted.
        with self.assertRaises(archive.SourceIntegrityError):
            archive.backup_session(self.session, self.backups, repair=True)
        self.assertEqual(self.copy.joinpath("master.mkv").read_bytes(), good[:1000])
        self.assertEqual([p.name for p in self.copy.iterdir() if "partial" in p.name or "replacement" in p.name], [])
        self.assertEqual(history.events(self.session, "verify")[-1]["result"], "failed")

    def test_corrupt_source_on_first_backup_leaves_no_master_behind(self):
        flip_byte(self.master)
        with self.assertRaises(archive.SourceIntegrityError):
            archive.backup_session(self.session, self.backups)
        self.assertFalse(self.copy.joinpath("master.mkv").exists())
        self.assertFalse(self.copy.joinpath("manifest.sha256").exists())

    def test_damaged_backup_is_detected_and_preserved(self):
        archive.backup_session(self.session, self.backups)
        flip_byte(self.copy / "master.mkv")
        damaged = self.copy.joinpath("master.mkv").read_bytes()
        result = archive.backup_session(self.session, self.backups)
        self.assertFalse(result.passed)
        self.assertEqual(result.verification.problems[0].status, "modified")
        self.assertEqual(self.copy.joinpath("master.mkv").read_bytes(), damaged)
        self.assertEqual(archive.archive_state(self.session), "verification_failed")

        repaired = archive.backup_session(self.session, self.backups, repair=True)
        self.assertTrue(repaired.passed)
        self.assertEqual(self.copy.joinpath("master.mkv").read_bytes(), self.master.read_bytes())
        aside = self.copy / repaired.repaired[0]["damaged_copy_kept_as"]
        self.assertEqual(aside.read_bytes(), damaged)
        self.assertEqual(archive.archive_state(self.session), "verified")

    def test_copy_that_reads_back_differently_is_rejected(self):
        real = _io.hash_file

        def faulty(path, *args, **kwargs):
            digest, size = real(path, *args, **kwargs)
            return ("0" * 64 if Path(path).name == ".master.mkv.capture-partial" else digest), size

        with patch.object(backup, "hash_file", faulty), self.assertRaises(archive.BackupError) as raised:
            archive.backup_session(self.session, self.backups)
        self.assertIn("does not match", str(raised.exception))
        self.assertEqual(list(self.copy.iterdir()), [])

    def test_interrupted_backup_resumes_without_recopying(self):
        calls = []

        def stop_after_master():
            calls.append(1)
            return self.copy.joinpath("master.mkv").exists()

        with self.assertRaises(archive.Cancelled):
            archive.backup_session(self.session, self.backups, cancelled=stop_after_master)
        self.assertTrue(self.copy.joinpath("master.mkv").exists())
        self.assertFalse(self.copy.joinpath("manifest.sha256").exists())
        self.assertEqual([p.name for p in self.copy.iterdir() if "partial" in p.name], [])
        result = archive.backup_session(self.session, self.backups)
        self.assertTrue(result.passed)
        self.assertIn("master.mkv", result.already_present)
        self.assertNotIn("master.mkv", result.copied)

    def test_second_backup_updates_notes_and_keeps_masters(self):
        archive.backup_session(self.session, self.backups)
        (self.session / "tape.json").write_text('{"name": "Renamed"}\n')
        result = archive.backup_session(self.session, self.backups)
        self.assertEqual(result.copied, ["tape.json"])
        self.assertEqual(self.copy.joinpath("tape.json").read_text(), '{"name": "Renamed"}\n')

    def test_different_recording_with_the_same_name_is_refused(self):
        archive.backup_session(self.session, self.backups)
        good = self.snapshot(self.copy)
        other = self.root / "elsewhere" / "Tape-001"
        other.mkdir(parents=True)
        (other / "master.mkv").write_bytes(b"a different tape")
        archive.generate_manifest(other)
        with self.assertRaises(archive.BackupConflict):
            archive.backup_session(other, self.backups, repair=True)
        self.assertEqual(self.snapshot(self.copy), good)

    def test_backup_inside_the_session_is_refused(self):
        with self.assertRaises(archive.BackupError):
            archive.backup_session(self.session, self.session.parent)
        inside = self.session / "backup"
        inside.mkdir()
        with self.assertRaises(archive.BackupError):
            archive.backup_session(self.session, inside)

    def test_later_backup_check_detects_decay_and_shares_history(self):
        archive.backup_session(self.session, self.backups)
        self.assertTrue(archive.verify_backup(self.session, self.backups).passed)
        flip_byte(self.copy / "master.mkv")
        (self.copy / "manifest.sha256").write_text(  # A tampered backup manifest must not hide it.
            manifest.format_manifest({"master.mkv": sha(self.copy.joinpath("master.mkv").read_bytes())})
        )
        result = archive.verify_backup(self.session, self.backups)
        self.assertFalse(result.passed)
        self.assertEqual(archive.archive_state(self.session), "verification_failed")
        self.assertEqual(archive.last_verification(self.session, self.copy)["result"], "failed")
        ids = lambda folder: {event["id"] for event in history.events(folder)}  # noqa: E731
        self.assertEqual(ids(self.session), ids(self.copy))
        self.assertTrue(archive.verify_session(self.session).passed)  # The original is still good.

    def test_checks_made_on_the_backup_come_home_on_the_next_backup(self):
        archive.backup_session(self.session, self.backups)
        made = history.events(self.copy)
        archive.verify_session(self.copy)
        extra = [event for event in history.events(self.copy) if event not in made]
        archive.backup_session(self.session, self.backups)
        self.assertIn(extra[0]["id"], [event["id"] for event in history.events(self.session)])

    def test_restore_from_backup(self):
        archive.backup_session(self.session, self.backups)
        original = self.master.read_bytes()
        shutil.rmtree(self.session)
        restored_library = self.root / "restored"
        restored_library.mkdir()
        result = archive.backup_session(self.copy, restored_library)
        self.assertTrue(result.passed)
        restored = restored_library / "Tape-001"
        self.assertEqual(restored.joinpath("master.mkv").read_bytes(), original)
        self.assertTrue(archive.verify_session(restored).passed)

    def test_state_is_local_only_before_any_backup(self):
        self.assertEqual(archive.archive_state(self.session), "local_only")

    def test_session_without_checksums_is_not_backed_up_blind(self):
        (self.session / "manifest.sha256").unlink()
        with self.assertRaises(archive.ManifestMissing):
            archive.backup_session(self.session, self.backups)
        self.assertFalse(self.copy.exists())


class CommandLineTests(ArchiveCase):
    def run_cli(self, *arguments):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main([str(argument) for argument in arguments])
        return code, out.getvalue(), err.getvalue()

    def test_checksum_verify_backup_status(self):
        self.assertEqual(self.run_cli("verify", self.session)[0], 2)  # No checksums yet.
        code, out, _ = self.run_cli("checksum", self.session)
        self.assertEqual(code, 0)
        self.assertIn("master.mkv", out)
        code, out, _ = self.run_cli("verify", "--library", self.session.parent)
        self.assertEqual((code, "PASSED" in out), (0, True))
        code, out, _ = self.run_cli("verify", self.session, "--older-than", 30)
        self.assertIn("skipped", out)
        code, out, _ = self.run_cli("backup", self.session, "--to", self.backups)
        self.assertEqual((code, "PASSED" in out), (0, True))
        self.assertEqual(self.run_cli("verify", self.session, "--backup", self.backups)[0], 0)
        code, out, _ = self.run_cli("status", self.session)
        self.assertIn("archive state: verified", out)

    def test_integrity_failure_exits_one(self):
        self.run_cli("checksum", self.session)
        flip_byte(self.master)
        code, out, _ = self.run_cli("verify", self.session)
        self.assertEqual(code, 1)
        self.assertIn("master.mkv (master) is modified", out)
        code, _, err = self.run_cli("backup", self.session, "--to", self.backups)
        self.assertEqual(code, 1)
        self.assertIn("does not match", err)

    def test_backup_creates_missing_checksums_and_says_so(self):
        code, out, _ = self.run_cli("backup", self.session, "--to", self.backups)
        self.assertEqual(code, 0)
        self.assertIn("created them now", out)

    def test_unavailable_backup_drive_exits_two(self):
        self.run_cli("checksum", self.session)
        code, _, err = self.run_cli("backup", self.session, "--to", self.root / "missing")
        self.assertEqual(code, 2)
        self.assertIn("not available", err)

    def test_module_entry_point(self):
        environment = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}
        run = subprocess.run(
            [sys.executable, "-m", "capture.archive", "checksum", str(self.session)],
            capture_output=True,
            text=True,
            env=environment,
        )
        self.assertEqual(run.returncode, 0, run.stderr)


if __name__ == "__main__":
    unittest.main()
