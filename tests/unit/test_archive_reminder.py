"""Which recordings are due to be checked again (capture.archive.reminder)."""

import json
from datetime import UTC, datetime, timedelta

from capture import archive
from capture.archive import history, reminder

NOW = datetime(2027, 6, 1, tzinfo=UTC)


def make(root, name, checksummed_days_ago=None):
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "master.mkv").write_bytes(b"\x05" * 4096)
    if checksummed_days_ago is not None:
        archive.generate_manifest(folder)
        retime(folder, "generate", checksummed_days_ago)
    return folder


def retime(folder, kind, days_ago):
    """Move the newest event of ``kind`` into the past."""
    path = folder / history.HISTORY_PATH
    document = json.loads(path.read_text())
    event = [item for item in document["events"] if item["kind"] == kind][-1]
    event["at"] = (NOW - timedelta(days=days_ago)).isoformat(timespec="seconds")
    path.write_text(json.dumps(document))


def check(folder, days_ago):
    archive.verify_session(folder)
    retime(folder, "verify", days_ago)


def names(due):
    return [item.path.name for item in due]


def test_a_recording_is_due_once_its_last_passing_check_is_older_than_the_limit(tmp_path):
    old = make(tmp_path, "Old", 400)
    check(old, 200)
    recent = make(tmp_path, "Recent", 400)
    check(recent, 20)
    due = reminder.due_sessions([old, recent], 180, NOW)
    assert names(due) == ["Old"]
    assert due[0].ever_checked and due[0].days_ago(NOW) == 200


def test_a_recording_never_checked_counts_from_when_its_checksums_were_made(tmp_path):
    fresh = make(tmp_path, "Fresh", 3)
    aged = make(tmp_path, "Aged", 181)
    due = reminder.due_sessions([fresh, aged], 180, NOW)
    assert names(due) == ["Aged"] and not due[0].ever_checked


def test_longest_overdue_comes_first(tmp_path):
    folders = [make(tmp_path, name, days) for name, days in (("B", 300), ("C", 900), ("A", 500))]
    assert names(reminder.due_sessions(folders, 180, NOW)) == ["C", "A", "B"]


def test_no_reminder_without_checksums_or_after_a_failed_check(tmp_path):
    bare = make(tmp_path, "Bare")
    failed = make(tmp_path, "Failed", 400)
    (failed / "master.mkv").write_bytes(b"\x06" * 4096)
    check(failed, 300)
    assert archive.last_verification(failed)["result"] == "failed"
    assert reminder.due_sessions([bare, failed, tmp_path / "gone"], 180, NOW) == []


def test_zero_days_turns_the_reminder_off(tmp_path):
    aged = make(tmp_path, "Aged", 5000)
    assert reminder.due_sessions([aged], 0, NOW) == []


def test_a_damaged_history_falls_back_to_the_checksum_file_date(tmp_path):
    folder = make(tmp_path, "Damaged", 400)
    (folder / history.HISTORY_PATH).write_text("{not json")
    assert reminder.due_sessions([folder], 180, NOW) == []  # the manifest was written just now
    assert names(reminder.due_sessions([folder], 180, NOW + timedelta(days=365))) == ["Damaged"]


def test_checking_again_clears_the_reminder(tmp_path):
    folder = make(tmp_path, "Tape", 400)
    assert names(reminder.due_sessions([folder], 180, NOW)) == ["Tape"]
    archive.verify_session(folder)
    retime(folder, "verify", 0)
    assert reminder.due_sessions([folder], 180, NOW) == []
