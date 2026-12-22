import hashlib
import shutil
import subprocess

import pytest

from capture.library import thumbnails
from capture.library.index import LibraryIndex, probe_duration
from capture.library.thumbnails import make_contact_sheet, make_thumbnail

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg and ffprobe are required"
)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def image_size(path):
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return tuple(int(value) for value in out.stdout.strip().split(","))


@pytest.fixture(scope="module")
def session(tmp_path_factory):
    root = tmp_path_factory.mktemp("Tapes") / "Tape-001"
    root.mkdir()
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=720x576:rate=25",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            "3",
            "-vf",
            "setfield=bff,setsar=16/15",
            "-c:v",
            "ffv1",
            "-level",
            "3",
            "-flags",
            "+ilme+ildct",
            "-pix_fmt",
            "yuv422p",
            "-c:a",
            "pcm_s16le",
            str(root / "master.mkv"),
        ],
        check=True,
    )
    return root


def test_thumbnail_and_contact_sheet_go_to_previews_and_leave_the_master_alone(session):
    before, stat = sha(session / "master.mkv"), (session / "master.mkv").stat().st_mtime_ns
    assert probe_duration(session / "master.mkv") == pytest.approx(3.0, abs=0.05)

    thumb = make_thumbnail(session)
    assert thumb and thumb.created and thumb.path == session / "previews" / "thumbnail.jpg"
    assert image_size(thumb.path) == (320, 240)

    again = make_thumbnail(session)
    assert again.path == thumb.path and not again.created  # kept unless forced
    assert make_thumbnail(session, at_fraction=0.9, force=True).created

    sheet = make_contact_sheet(session, columns=3, rows=2)
    assert sheet and sheet.path == session / "previews" / "contact-sheet.jpg"
    assert image_size(sheet.path) == (720, 360)

    assert sorted(p.name for p in session.iterdir()) == ["master.mkv", "previews"]
    assert sorted(p.name for p in (session / "previews").iterdir()) == ["contact-sheet.jpg", "thumbnail.jpg"]
    assert sha(session / "master.mkv") == before and (session / "master.mkv").stat().st_mtime_ns == stat

    record = LibraryIndex(session.parent).rebuild()[0]
    assert record.thumbnail == str(thumb.path) and record.duration_seconds == pytest.approx(3.0, abs=0.05)


def test_failures_give_a_reason_instead_of_raising(session, tmp_path, monkeypatch):
    empty = tmp_path / "Tape-002"
    empty.mkdir()
    assert make_thumbnail(empty).reason == "The master file is missing."
    assert not (empty / "previews").exists()

    broken = tmp_path / "Tape-003"
    broken.mkdir()
    (broken / "master.mkv").write_bytes(b"this is not video")
    result = make_thumbnail(broken)
    assert result.path is None and "FFmpeg failed" in result.reason
    assert list((broken / "previews").iterdir()) == []  # no temporary files left behind
    assert not make_contact_sheet(broken)
    assert make_contact_sheet(session, columns=0).path is None

    monkeypatch.setattr(thumbnails.shutil, "which", lambda name: None)
    missing = make_thumbnail(session, force=True)
    assert missing.path is None and "not installed" in missing.reason
