"""Post-capture checks run as background jobs: queued, paused under strain, restarted after an interruption.

These use stand-in check commands, so they prove the queue and the window's handling, not
the check itself (that runs on the real recorder in ``test_recording.py``).
"""

import json
import shutil
import sys
import time
from pathlib import Path

import pytest

from capture.metadata.session import load_session
from capture.metadata.states import IntegrityState
from capture.reliability import jobs
from capture.ui import background_checks
from capture.ui.background_checks import BackgroundChecks
from capture.ui.main_window import RecordTab

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "reliability"))
import faults  # noqa: E402

QUICK = [sys.executable, "-c", "pass"]
SLOW = [sys.executable, "-c", "import time; time.sleep(60)"]
BROKEN = [sys.executable, "-c", "import sys; sys.exit('simulated crash of the check')"]


@pytest.fixture
def command(monkeypatch):
    """Choose what the check command is: ``command.argv = [...]``."""

    class Choice:
        argv = QUICK

    monkeypatch.setattr(background_checks, "verification_command", lambda folder: list(Choice.argv))
    return Choice


@pytest.fixture
def make_checks(qapp, tmp_path):
    made = []

    def build(**options):
        checks = BackgroundChecks(state_folder=tmp_path / "state", **options)
        made.append(checks)
        return checks

    yield build
    for checks in made:
        checks.shutdown()


def test_a_check_runs_to_the_end_and_reports_once(make_checks, command, wait_until, tmp_path):
    checks = make_checks()
    ended = []
    checks.finished.connect(lambda folder, problem: ended.append((folder, problem)))
    checks.add(tmp_path / "tape-a")
    checks.add(tmp_path / "tape-a")  # asking twice queues it once
    assert checks.unfinished() == [str(tmp_path / "tape-a")]
    assert "tape-a" in checks.describe()
    wait_until(lambda: ended, 20, "the check to end")
    assert ended == [(str(tmp_path / "tape-a"), "")]
    assert checks.unfinished() == [] and checks.describe() == ""
    assert ended == [(str(tmp_path / "tape-a"), "")]


def test_a_check_that_crashes_is_reported_as_not_finished(make_checks, command, wait_until, tmp_path):
    command.argv = BROKEN
    checks = make_checks()
    ended = []
    checks.finished.connect(lambda folder, problem: ended.append(problem))
    checks.add(tmp_path / "tape-a")
    wait_until(lambda: ended, 20, "the check to end")
    assert "Exited with status 1" in ended[0]
    logs = list((tmp_path / "state" / "logs" / "checks").glob("verification-*.log"))
    assert logs and "simulated crash" in logs[0].read_text()  # the reason is kept for diagnostics


def test_a_running_check_is_paused_while_the_recording_is_under_strain(make_checks, command, wait_until, tmp_path):
    command.argv = SLOW
    situation = {"recording": True, "health": {"seconds_since_last_write": 0.1}}
    checks = make_checks(recording=lambda: situation["recording"], health=lambda: situation["health"])
    checks.governor.policy = type(checks.governor.policy)(load_per_cpu_limit=1e9)  # this machine's load is not the test
    job = checks.add(tmp_path / "tape-a")
    wait_until(lambda: job.state == jobs.RUNNING, 20, "the check to start beside a healthy recording")
    situation["health"] = {"seconds_since_last_write": 4.0}  # the master stopped growing
    wait_until(lambda: job.state == jobs.PAUSED, 20, "the check to be paused")
    assert "paused to protect the recording" in checks.describe()
    assert "has not grown" in job.message
    situation["recording"] = False  # the recording ended
    wait_until(lambda: job.state == jobs.RUNNING, 20, "the check to carry on")


def test_only_one_check_runs_beside_a_recording(make_checks, command, wait_until, tmp_path):
    command.argv = SLOW
    checks = make_checks(recording=lambda: True)
    checks.governor.policy = type(checks.governor.policy)(load_per_cpu_limit=1e9)
    first, second = checks.add(tmp_path / "tape-a"), checks.add(tmp_path / "tape-b")
    wait_until(lambda: first.state == jobs.RUNNING, 20, "the first check to start")
    deadline = time.monotonic() + 1.5
    wait_until(lambda: time.monotonic() > deadline, 5, "a few more polls")
    assert second.state == jobs.PENDING
    assert "+1 more" in checks.describe()


def test_a_check_cut_off_by_closing_the_app_starts_again_next_time(make_checks, command, wait_until, tmp_path):
    command.argv = SLOW
    first_run = make_checks()
    job = first_run.add(tmp_path / "tape-a")
    wait_until(lambda: job.state == jobs.RUNNING, 20, "the check to start")
    first_run.shutdown()
    stored = json.loads((tmp_path / "state" / "background-checks.json").read_text())["jobs"]
    assert [(entry["state"], entry["interruptions"]) for entry in stored] == [(jobs.PENDING, 1)]

    second_run = make_checks()
    assert second_run.unfinished() == [str(tmp_path / "tape-a")]
    again = second_run.queue.jobs[0]
    wait_until(lambda: again.state == jobs.RUNNING, 20, "the check to start again")
    assert again.attempts == 2


def test_postponed_checks_wait_until_resumed(make_checks, command, wait_until, tmp_path):
    checks = make_checks(recording=lambda: True)
    checks.governor.policy = type(checks.governor.policy)(load_per_cpu_limit=1e9, max_jobs_recording=0)
    ended = []
    checks.finished.connect(lambda folder, problem: ended.append(problem))
    job = checks.add(tmp_path / "tape-a")
    checks.postpone(tmp_path / "tape-a")
    assert job.state == jobs.POSTPONED and "postponed" in checks.describe()
    checks.governor.policy = type(checks.governor.policy)(load_per_cpu_limit=1e9)
    deadline = time.monotonic() + 1.2
    wait_until(lambda: time.monotonic() > deadline, 5, "a few polls")
    assert job.state == jobs.POSTPONED and not ended
    checks.resume(tmp_path / "tape-a")
    wait_until(lambda: ended, 20, "the resumed check to end")
    assert ended == [""]


# ---- the Record tab


@pytest.fixture
def make_tab(qapp, settings, tmp_path, monkeypatch):
    monkeypatch.setenv("CAPTURE_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "captures").mkdir()
    tabs = []

    def build():
        tab = RecordTab(settings)
        tabs.append(tab)
        return tab

    yield build
    for tab in tabs:
        tab.shutdown()
        tab.deleteLater()


def unchecked_session(folder):
    """A recording that finished normally but whose check never ran (for example: power cut after the stop)."""
    session = faults.complete_session(folder)
    report = json.loads((session / "report.json").read_text())
    del report["automatic_checks"]
    (session / "report.json").write_text(json.dumps(report))
    return faults.old(session)


@pytest.mark.ffmpeg
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required")
def test_unchecked_recordings_are_queued_at_startup_and_a_failed_check_never_reads_as_passed(
    make_tab, command, wait_until, tmp_path
):
    command.argv = BROKEN
    session = unchecked_session(tmp_path / "captures" / "wedding-1994")
    before = faults.sha256(session / "master.mkv")
    tab = make_tab()
    announced = []
    tab.recorded.connect(lambda folder, passed: announced.append((folder, passed)))
    tab.find_interrupted()
    assert tab.checks.unfinished() == [str(session)]
    assert tab.recover_button.isHidden()  # nothing to recover: the file is complete
    wait_until(lambda: announced, 30, "the check to end")
    assert announced == [(str(session), False)]
    assert load_session(session).state.integrity is IntegrityState.INCONCLUSIVE
    assert json.loads((session / "tape.json").read_text())["checks"] == "inconclusive"
    assert "could not be checked" in tab.checks_label.text()
    assert faults.sha256(session / "master.mkv") == before


# ---- conversions give way to a recording under strain


def test_conversions_pause_while_a_recording_is_under_strain_and_resume_after(make_window):
    window = make_window()
    window.workload_timer.stop()  # driven by hand below
    window.conversion_governor.policy = type(window.conversion_governor.policy)(load_per_cpu_limit=1e9, resume_after=0)
    state = {"running": True}
    calls = []
    switch = window.conversion_switch.target
    switch.running = lambda: state["running"]
    switch.pause = lambda: (calls.append("pause"), state.update(running=False))
    switch.resume = lambda: (calls.append("resume"), state.update(running=True))
    record = window.record

    window.govern_conversions()  # nothing is recording
    assert calls == []
    record.state, record.last_health = "recording", {"seconds_since_last_write": 0.1}
    window.govern_conversions()  # a healthy recording: conversions carry on
    assert calls == []
    record.last_health = {"seconds_since_last_write": 5.0}
    window.govern_conversions()
    assert calls == ["pause"]
    assert "Paused to protect the recording" in window.convert.queue_status.text()
    record.last_health = {"seconds_since_last_write": 0.1}
    window.govern_conversions()
    window.govern_conversions()
    assert calls == ["pause", "resume"]
    record.state = "idle"


def test_the_real_convert_tab_is_frozen_and_released_by_the_same_calls(make_window):
    convert = make_window().convert
    convert.pause_for_recording()  # nothing running: harmless
    convert.resume_after_recording()
    assert not convert.running()
    assert not convert.jobs_queue.paused  # a queue that was never started is not marked paused or started
