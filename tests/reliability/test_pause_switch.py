"""Pausing other work for a recording never overrides the operator's own pause."""

import unittest

from capture.reliability.workload import Decision, PauseSwitch


class Work:
    def __init__(self, running=True):
        self.is_running, self.calls = running, []

    def running(self):
        return self.is_running

    def pause(self):
        self.calls.append("pause")
        self.is_running = False

    def resume(self):
        self.calls.append("resume")
        self.is_running = True


STRAIN = Decision(0, True, ("the master has not grown for 4.0s",))
CALM = Decision(1, False)


class Switch(unittest.TestCase):
    def test_running_work_is_paused_under_strain_and_resumed_when_calm(self):
        work = Work()
        switch = PauseSwitch(work)
        self.assertEqual(switch.apply(STRAIN), "paused")
        self.assertEqual(switch.reasons, STRAIN.reasons)
        self.assertIsNone(switch.apply(STRAIN))  # already paused: nothing more to do
        self.assertEqual(switch.apply(CALM), "resumed")
        self.assertIsNone(switch.apply(CALM))
        self.assertEqual(work.calls, ["pause", "resume"])

    def test_work_the_operator_paused_is_never_resumed_here(self):
        work = Work(running=False)
        switch = PauseSwitch(work)
        self.assertIsNone(switch.apply(STRAIN))
        self.assertIsNone(switch.apply(CALM))
        self.assertEqual(work.calls, [])

    def test_work_the_operator_restarted_during_strain_is_paused_again_but_not_double_resumed(self):
        work = Work()
        switch = PauseSwitch(work)
        switch.apply(STRAIN)
        work.is_running = True  # the operator pressed Start
        self.assertEqual(switch.apply(STRAIN), "paused")
        work.is_running = True  # and again, then the strain ends
        self.assertIsNone(switch.apply(CALM))  # it is already running
        self.assertEqual(work.calls, ["pause", "pause"])


if __name__ == "__main__":
    unittest.main()
