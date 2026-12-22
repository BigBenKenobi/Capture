"""The first-run setup window, driven with canned check results."""

import pytest

import capture
from capture.firstrun.checks import OK, PENDING, PROBLEM, WARNING, CheckResult
from capture.settings.store import SettingsStore
from capture.ui.setup_dialog import ResultRow, SetupDialog, setup_needed


def result(identifier, status, action=""):
    return CheckResult(
        identifier, identifier.replace("_", " ").title(), status, f"{identifier} is {status}.", action=action
    )


READY = [result("tools", OK), result("video_device", OK), result("audio_device", OK)]
NO_DEVICE = [result("tools", OK), result("video_device", PENDING, "Plug it in."), result("audio_device", PENDING)]
BROKEN = [
    result("tools", PROBLEM, "Run: sudo dnf install <ffmpeg>"),
    result("video_device", OK),
    result("audio_device", OK),
    result("encoders", WARNING, "Optional."),
]


@pytest.fixture
def store(tmp_path):
    return SettingsStore.load(tmp_path / "config" / "settings.json")


@pytest.fixture
def open_dialog(qapp, store, tmp_path):
    dialogs = []

    def build(results, **kwargs):
        calls = []

        def runner(folder, with_test_recording=False, progress=None):
            calls.append({"folder": folder, "with_test_recording": with_test_recording})
            produced = list(results)
            if with_test_recording:
                produced.append(result("test_recording", OK))
            for item in produced:
                progress(item)
            return produced

        dialog = SetupDialog(store, folder=tmp_path / "captures", runner=runner, **kwargs)
        dialog.calls = calls
        dialog.show()
        dialog.wait()
        dialogs.append(dialog)
        return dialog

    yield build
    for dialog in dialogs:
        dialog.wait()
        dialog.close()
        dialog.deleteLater()
    qapp.processEvents()


def rows(dialog):
    return dialog.findChildren(ResultRow)


def test_ready_computer(open_dialog, tmp_path):
    dialog = open_dialog(READY)
    assert dialog.calls == [{"folder": tmp_path / "captures", "with_test_recording": False}]
    assert len(rows(dialog)) == 3
    assert dialog.headline.text() == "Capture is ready to record."
    assert dialog.done_button.text() == "Start using Capture"
    assert dialog.progress.isHidden() and dialog.again.isEnabled()


def test_missing_device_is_not_presented_as_a_failure(open_dialog):
    dialog = open_dialog(NO_DEVICE)
    assert "Connect the capture device" in dialog.headline.text()
    assert dialog.done_button.text() == "Continue"
    assert rows(dialog)[1].status.text() == "Waiting"


def test_problems_say_what_to_do_and_text_is_not_interpreted_as_markup(open_dialog):
    dialog = open_dialog(BROKEN)
    assert "not ready" in dialog.headline.text() and "1 thing below" in dialog.headline.text()
    assert dialog.done_button.text() == "Continue anyway"
    problem = rows(dialog)[0]
    assert problem.status.text() == "Needs fixing"
    assert "What to do:" in problem.text.text() and "&lt;ffmpeg&gt;" in problem.text.text()
    assert problem.accessibleName().startswith("Needs fixing. Tools.")
    assert "sudo dnf install <ffmpeg>" in problem.accessibleName()


def test_status_is_a_word_not_only_a_colour(open_dialog):
    dialog = open_dialog(BROKEN)
    assert [row.status.text() for row in rows(dialog)] == ["Needs fixing", "Ready", "Ready", "Note"]


def test_test_recording_only_on_request_and_replaces_the_list(qapp, open_dialog):
    dialog = open_dialog(READY)
    dialog.test.click()
    dialog.wait()
    qapp.processEvents()
    assert dialog.calls[-1]["with_test_recording"] is True
    assert [item.id for item in dialog.results] == ["tools", "video_device", "audio_device", "test_recording"]
    assert [row.result.id for row in rows(dialog)] == ["tools", "video_device", "audio_device", "test_recording"]


def test_copy_technical_details(qapp, open_dialog):
    dialog = open_dialog(BROKEN)
    dialog.copy.click()
    text = qapp.clipboard().text()
    assert f"Capture {capture.__version__}" in text and "PROBLEM Tools" in text


def test_continue_remembers_that_setup_was_seen(open_dialog, store):
    assert setup_needed(store)
    dialog = open_dialog(NO_DEVICE)
    dialog.done_button.click()
    assert dialog.result() == dialog.DialogCode.Accepted
    reloaded = SettingsStore.load(store.path)
    assert reloaded.get("setup.completed_version") == capture.__version__
    assert not setup_needed(reloaded)


def test_closing_the_window_without_continuing_shows_setup_again_next_time(open_dialog, store):
    dialog = open_dialog(READY)
    dialog.reject()
    assert setup_needed(SettingsStore.load(store.path))


def test_a_runner_that_fails_does_not_leave_the_window_stuck(qapp, store):
    def runner(folder, **kwargs):
        raise RuntimeError("boom")

    dialog = SetupDialog(store, folder="/tmp", runner=runner)
    dialog.wait()
    assert not dialog.running and dialog.again.isEnabled()
    assert "RuntimeError: boom" in dialog.technical_details()
    dialog.deleteLater()
