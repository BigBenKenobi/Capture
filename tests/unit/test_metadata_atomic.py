import json
import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

from capture.metadata import atomic


def test_write_then_read_round_trips_and_leaves_no_temporary_files(tmp_path):
    target = tmp_path / "session.json"
    atomic.write_json_atomic(target, {"tape": "Wedding 1994", "path": Path("/x/y")})
    assert atomic.read_json(target) == {"tape": "Wedding 1994", "path": "/x/y"}
    assert [entry.name for entry in tmp_path.iterdir()] == ["session.json"]
    assert target.read_text().endswith("\n")


def test_failed_write_keeps_the_previous_file_intact(tmp_path):
    target = tmp_path / "tape.json"
    atomic.write_json_atomic(target, {"tape": "original"})
    with patch("os.replace", side_effect=OSError("disk full")), pytest.raises(OSError):
        atomic.write_json_atomic(target, {"tape": "replacement"})
    assert json.loads(target.read_text()) == {"tape": "original"}
    assert [entry.name for entry in tmp_path.iterdir()] == ["tape.json"]


def test_unserialisable_value_never_truncates_the_target(tmp_path):
    target = tmp_path / "tape.json"
    atomic.write_json_atomic(target, {"tape": "original"})
    circular: dict = {}
    circular["self"] = circular
    with pytest.raises(ValueError):
        atomic.write_json_atomic(target, circular)
    assert json.loads(target.read_text()) == {"tape": "original"}
    assert [entry.name for entry in tmp_path.iterdir()] == ["tape.json"]


def test_replacing_a_file_keeps_its_permissions(tmp_path):
    target = tmp_path / "report.json"
    atomic.write_json_atomic(target, {})
    os.chmod(target, 0o640)
    atomic.write_json_atomic(target, {"again": True})
    assert stat.S_IMODE(target.stat().st_mode) == 0o640


def test_new_file_is_not_left_private_to_the_owner(tmp_path):
    target = tmp_path / "new.json"
    previous = os.umask(0o022)
    try:
        atomic.write_json_atomic(target, {})
    finally:
        os.umask(previous)
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (None, "is missing"),
        (b"", "is empty"),
        (b'{"tape": "cut off', "is damaged"),
        (b"\xff\xfe\x00", "cannot be read"),
    ],
)
def test_read_reports_missing_and_damaged_files_without_raising(tmp_path, content, expected):
    target = tmp_path / "tape.json"
    if content is not None:
        target.write_bytes(content)
    assert atomic.read_json(target, {"fallback": True}) == {"fallback": True}
    value, problem = atomic.read_json_checked(target)
    assert value is None
    assert expected in problem
