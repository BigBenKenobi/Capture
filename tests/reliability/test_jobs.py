import json
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import faults

from capture.reliability import jobs
from capture.reliability.health import HealthTracker
from capture.reliability.jobs import BackgroundRunner, JobQueue, integrity_state
from capture.reliability.workload import WorkloadGovernor, WorkloadPolicy, assess_risk

PYTHON = sys.executable
CALM = {"load": 0.1, "cpus": 4}


def script(code):
    return [PYTHON, "-c", code]


def run_until(runner, condition, timeout=20, **poll):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        runner.poll(**poll)
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError("background job did not reach the expected state in time")


def process_state(pid):
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]


class Queue(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "jobs.json"

    def test_queue_survives_restart_and_orders_by_priority(self):
        queue = JobQueue(self.path)
        queue.add("thumbnail", "/tapes/a", ["true"])
        queue.add("conversion", "/tapes/a", ["true"])
        queue.add("verification", "/tapes/b", ["true"])
        queue.add("verification", "/tapes/a", ["true"])
        reopened = JobQueue(self.path)
        self.assertEqual(
            [(job.kind, job.session) for job in reopened.waiting()],
            [
                ("verification", "/tapes/b"),
                ("verification", "/tapes/a"),
                ("conversion", "/tapes/a"),
                ("thumbnail", "/tapes/a"),
            ],
        )

    def test_same_work_is_not_queued_twice(self):
        queue = JobQueue(self.path)
        first = queue.add("verification", "/tapes/a", ["true"])
        self.assertIs(queue.add("verification", "/tapes/a", ["true"]), first)
        self.assertEqual(len(queue.jobs), 1)

    def test_postpone_and_resume(self):
        queue = JobQueue(self.path)
        job = queue.add("verification", "/tapes/a", ["true"])
        queue.postpone(job.id)
        self.assertEqual(JobQueue(self.path).waiting(), [])
        self.assertEqual(integrity_state(queue, "/tapes/a"), "pending")  # postponed is still unverified
        queue.resume(job.id)
        self.assertEqual(len(queue.waiting()), 1)

    def test_jobs_may_not_write_protected_files(self):
        queue = JobQueue(self.path)
        for name in ("master.mkv", "source.framehash", "report.json"):
            with self.assertRaises(ValueError):
                queue.add("conversion", "/tapes/a", ["true"], outputs=[f"/tapes/a/{name}"])

    def test_damaged_queue_file_is_set_aside(self):
        self.path.write_text('{"jobs": [{"id": ')
        queue = JobQueue(self.path)
        self.assertEqual(queue.jobs, [])
        self.assertIn("set aside", queue.problem)
        self.assertTrue(self.path.with_name("jobs.json.damaged-1").exists())
        queue.add("verification", "/tapes/a", ["true"])
        self.assertEqual(len(JobQueue(self.path).jobs), 1)

    def test_unknown_fields_and_bad_entries_are_tolerated(self):
        self.path.write_text(
            json.dumps(
                {
                    "jobs": [
                        {"id": "a", "kind": "verification", "session": "/t", "argv": ["true"], "future_field": 1},
                        {"nonsense": True},
                        "text",
                    ]
                }
            )
        )
        queue = JobQueue(self.path)
        self.assertEqual([job.id for job in queue.jobs], ["a"])


class Runner(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.queue = JobQueue(self.root / "jobs.json")
        self.runner = BackgroundRunner(self.queue, self.root / "logs")
        self.addCleanup(self.runner.shutdown)

    def test_job_runs_reports_progress_and_finishes(self):
        output = self.root / "out.txt"
        job = self.queue.add(
            "verification",
            "/tapes/a",
            script(
                "import sys,time\nprint('out_time_us=5000000', flush=True)\ntime.sleep(0.4)\n"
                f"open({str(output)!r}, 'w').write('ok')\nprint('progress=end', flush=True)"
            ),
            outputs=[output],
            total_seconds=10,
        )
        self.assertEqual(integrity_state(self.queue, "/tapes/a"), "pending")
        run_until(self.runner, lambda: job.progress == 0.5)
        self.assertEqual(integrity_state(self.queue, "/tapes/a"), "checking")
        run_until(self.runner, lambda: job.state == jobs.DONE)
        self.assertEqual((job.progress, output.read_text()), (1.0, "ok"))
        self.assertEqual(integrity_state(self.queue, "/tapes/a"), "done")
        self.assertEqual(JobQueue(self.root / "jobs.json").jobs[0].state, jobs.DONE)

    def test_failure_is_recorded_and_partial_output_removed(self):
        output = self.root / "copy.mp4"
        job = self.queue.add(
            "conversion",
            "/tapes/a",
            script(f"import sys\nopen({str(output)!r}, 'w').write('half')\nsys.stderr.write('boom')\nsys.exit(3)"),
            outputs=[output],
        )
        run_until(self.runner, lambda: job.state == jobs.FAILED)
        self.assertFalse(output.exists())
        self.assertIn("status 3", job.message)
        self.assertIn("boom", Path(job.log).read_text())
        self.queue.resume(job.id)  # retry
        run_until(self.runner, lambda: job.state == jobs.FAILED and job.attempts == 2)

    def test_command_that_cannot_start_fails_quietly(self):
        job = self.queue.add("conversion", "/tapes/a", ["/nonexistent/tool"])
        run_until(self.runner, lambda: job.state == jobs.FAILED)

    def test_runs_at_idle_priority(self):
        output = self.root / "nice.txt"
        job = self.queue.add(
            "verification",
            "/tapes/a",
            script(f"import os\nopen({str(output)!r}, 'w').write(str(os.nice(0)))"),
            outputs=[output],
        )
        run_until(self.runner, lambda: job.state == jobs.DONE)
        self.assertEqual(output.read_text(), "19")

    def test_concurrency_limit_and_priority_order(self):
        started = self.root / "order.txt"
        for kind in ("thumbnail", "conversion", "verification"):
            self.queue.add(
                kind,
                "/tapes/a",
                script(f"import time\nopen({str(started)!r}, 'a').write('{kind}\\n')\ntime.sleep(0.3)"),
            )
        self.assertEqual(self.runner.poll(max_running=1), 1)
        run_until(self.runner, lambda: all(job.state == jobs.DONE for job in self.queue.jobs), max_running=1)
        self.assertEqual(started.read_text().split(), ["verification", "conversion", "thumbnail"])

    def test_pause_and_resume_protect_a_recording(self):
        job = self.queue.add("verification", "/tapes/a", script("import time\ntime.sleep(0.6)"))
        self.runner.poll()
        pid = job.pid
        self.runner.poll(pause=True, reasons=("the master has not grown for 2.0s",))
        self.assertEqual(job.state, jobs.PAUSED)
        self.assertIn("protect the recording", job.message)
        deadline = time.monotonic() + 5
        while process_state(pid) != "T" and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(process_state(pid), "T")  # really stopped, not merely marked
        waiting = self.queue.add("conversion", "/tapes/a", script("pass"))
        self.runner.poll(pause=True, reasons=("the master has not grown for 2.0s",))
        self.assertEqual(waiting.state, jobs.PENDING)  # nothing new starts while paused
        self.assertEqual(integrity_state(self.queue, "/tapes/a"), "checking")
        run_until(self.runner, lambda: job.state == jobs.DONE and waiting.state == jobs.DONE)

    def test_cancel_running_job(self):
        output = self.root / "partial.mp4"
        job = self.queue.add(
            "conversion",
            "/tapes/a",
            script(f"import time\nopen({str(output)!r}, 'w').write('x')\ntime.sleep(60)"),
            outputs=[output],
        )
        run_until(self.runner, output.exists)
        self.runner.cancel(job.id)
        run_until(self.runner, lambda: job.pid is None)
        self.assertEqual(job.state, jobs.CANCELLED)
        self.assertFalse(output.exists())

    def test_shutdown_requeues_running_work(self):
        job = self.queue.add("verification", "/tapes/a", script("import time\ntime.sleep(60)"))
        self.runner.poll()
        pid = job.pid
        self.runner.shutdown()
        self.assertFalse(Path(f"/proc/{pid}").exists())
        reopened = JobQueue(self.root / "jobs.json")
        self.assertEqual((reopened.jobs[0].state, reopened.jobs[0].interruptions), (jobs.PENDING, 1))


class InterruptedVerification(unittest.TestCase):
    """Plan 2.11: an interrupted verification restarts or resumes."""

    def test_app_crash_mid_verification_restarts_the_job_cleanly(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            output, marker = root / "decoded.framehash", root / "runs.txt"
            code = (
                "import sys, time; sys.path.insert(0, sys.argv[1]);"
                "from capture.reliability.jobs import JobQueue, BackgroundRunner;"
                "q = JobQueue(sys.argv[2]);"
                "q.add('verification', '/tapes/a', [sys.executable, '-c', sys.argv[3]], outputs=[sys.argv[4]]);"
                "r = BackgroundRunner(q); r.poll(); print('running', flush=True); time.sleep(60)"
            )
            work = (
                f"import os, time\nopen({str(marker)!r}, 'a').write('run\\n')\n"
                f"fd = os.open({str(output)!r}, os.O_WRONLY | os.O_CREAT | os.O_EXCL)\n"  # like ffmpeg -n
                f"os.write(fd, b'partial')\n"
                f"time.sleep(60 if len(open({str(marker)!r}).readlines()) == 1 else 0)\n"
                f"os.write(fd, b' complete')"
            )
            app = subprocess.Popen(
                [PYTHON, "-c", code, str(faults.SRC), str(root / "jobs.json"), work, str(output)],
                stdout=subprocess.PIPE,
            )
            self.assertEqual(app.stdout.readline().strip(), b"running")
            deadline = time.monotonic() + 10
            while not output.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            stale = json.loads((root / "jobs.json").read_text())["jobs"][0]
            self.assertEqual(stale["state"], jobs.RUNNING)
            app.send_signal(signal.SIGKILL)
            app.wait()
            app.stdout.close()
            self.assertTrue(Path(f"/proc/{stale['pid']}").exists())  # the orphaned worker is still going

            queue = JobQueue(root / "jobs.json")  # the app starts again
            job = queue.jobs[0]
            self.assertEqual((job.state, job.interruptions), (jobs.PENDING, 1))
            self.assertFalse(output.exists())  # the half-written result was cleared
            self.assertEqual(integrity_state(queue, "/tapes/a"), "pending")  # visibly unverified
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    if process_state(stale["pid"]) == "Z":
                        break
                except OSError:
                    break
                time.sleep(0.02)
            else:
                self.fail("the orphaned worker was not stopped")
            runner = BackgroundRunner(queue)
            run_until(runner, lambda: job.state == jobs.DONE)
            self.assertEqual(output.read_text(), "partial complete")
            self.assertEqual(len(marker.read_text().split()), 2)


class Workload(unittest.TestCase):
    def health(self, **changes):
        return {
            "seconds_since_last_write": 0.1,
            "disk_level": "ok",
            "missing_frames": 0,
            "active_signal_events": [],
            **changes,
        }

    def test_idle_allows_more_than_recording(self):
        governor = WorkloadGovernor(WorkloadPolicy(max_jobs_idle=3))
        self.assertEqual(governor.decide(0, recording=False).max_running, 3)
        decision = governor.decide(1, recording=True, health=self.health(), **CALM)
        self.assertEqual((decision.max_running, decision.pause), (1, False))

    def test_each_risk_pauses_background_work(self):
        for changes, load, word in (
            ({"seconds_since_last_write": 3.0}, 0.1, "not grown"),
            ({"disk_level": "critical"}, 0.1, "disk space"),
            ({"active_signal_events": [{"kind": "write_stall", "certainty": "proven"}]}, 0.1, "fault"),
            ({"missing_frames": 2}, 0.1, "missing"),
            ({}, 3.9, "busy"),
        ):
            decision = WorkloadGovernor().decide(0, True, self.health(**changes), load=load, cpus=4)
            self.assertEqual((decision.max_running, decision.pause), (0, True), word)
            self.assertTrue(any(word in reason for reason in decision.reasons), decision.reasons)

    def test_suspected_events_and_clipping_do_not_pause(self):
        events = [{"kind": "frozen_video", "certainty": "suspected"}, {"kind": "audio_clipping", "certainty": "proven"}]
        self.assertEqual(assess_risk(self.health(active_signal_events=events), **CALM), [])

    def test_work_resumes_only_after_a_calm_period(self):
        governor = WorkloadGovernor(WorkloadPolicy(resume_after=30))
        self.assertTrue(governor.decide(0, True, self.health(seconds_since_last_write=4), **CALM).pause)
        self.assertTrue(governor.decide(10, True, self.health(), **CALM).pause)
        self.assertTrue(governor.decide(35, True, self.health(), **CALM).pause)  # calm since t=10
        self.assertFalse(governor.decide(41, True, self.health(), **CALM).pause)
        self.assertTrue(governor.decide(42, True, self.health(disk_level="stop"), **CALM).pause)
        self.assertFalse(governor.decide(43, False).pause)  # recording over: everything may run

    def test_accepts_a_real_snapshot(self):
        tracker = HealthTracker()
        tracker.packet(0, 0.0, 0.04, 1000, observed_at=0.0)
        self.assertEqual(assess_risk(tracker.snapshot(0.5), **CALM), [])
        self.assertIn("not grown", assess_risk(tracker.snapshot(5.0), **CALM)[0])

    def test_governor_drives_the_runner(self):
        with tempfile.TemporaryDirectory() as folder:
            queue = JobQueue(Path(folder) / "jobs.json")
            runner = BackgroundRunner(queue)
            self.addCleanup(runner.shutdown)
            job = queue.add("verification", "/tapes/a", script("import time\ntime.sleep(0.3)"))
            governor = WorkloadGovernor(WorkloadPolicy(resume_after=0))
            for health in (self.health(), self.health(seconds_since_last_write=5)):
                decision = governor.decide(0, True, health, **CALM)
                runner.poll(decision.max_running, decision.pause, decision.reasons)
            self.assertEqual(job.state, jobs.PAUSED)
            decision = governor.decide(1, True, self.health(), **CALM)
            run_until(runner, lambda: job.state == jobs.DONE, max_running=decision.max_running, pause=decision.pause)


if __name__ == "__main__":
    unittest.main()
