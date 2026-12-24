"""Only one Capture window may use the shared job files at a time."""

import subprocess
import sys

from capture.ui.single_instance import SingleInstance

HOLD = """
import sys, time
from PySide6.QtCore import QCoreApplication
from capture.ui.single_instance import SingleInstance
app = QCoreApplication([])
instance = SingleInstance(sys.argv[1])
print("held" if instance.acquire() else "refused", flush=True)
sys.stdin.read()
"""


def test_second_start_is_refused_and_asks_the_first_window_forward(qapp, tmp_path, wait_until):
    first = SingleInstance(tmp_path)
    assert first.acquire()
    calls = []
    first.listen(lambda: calls.append(1))
    other = subprocess.run(
        [sys.executable, "-c", HOLD, str(tmp_path)], input="", capture_output=True, text=True, timeout=60
    )
    assert other.stdout.strip() == "refused", other.stderr
    second = SingleInstance(tmp_path)
    assert second.ask_first_window()
    wait_until(lambda: calls, 5, "the first window to be asked forward")
    first.release()
    again = SingleInstance(tmp_path)
    assert again.acquire()
    again.release()


def test_lock_left_by_a_killed_capture_is_taken_over(qapp, tmp_path):
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD, str(tmp_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        assert not SingleInstance(tmp_path).acquire()
    finally:
        holder.kill()
        holder.wait()
    instance = SingleInstance(tmp_path)
    assert instance.acquire()
    instance.release()


def test_a_different_state_folder_is_a_different_capture(qapp, tmp_path):
    one, two = SingleInstance(tmp_path / "a"), SingleInstance(tmp_path / "b")
    assert one.acquire() and two.acquire()
    one.release()
    two.release()
