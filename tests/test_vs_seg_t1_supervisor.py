"""Process-lifecycle tests for the isolated VS-Seg desktop supervisor."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_vs_seg_t1_adapter import _orientations, _request, _series

from vs_seg_t1_adapter import prepare_vs_t1_image
from vs_seg_t1_supervisor import VSWorkerSupervisor
from vs_seg_t1_worker import stage_vs_t1_worker_job


class VSWorkerSupervisorTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.series = _series(_orientations()["oblique"])
        self.prepared = prepare_vs_t1_image(_request(self.series), self.series)
        self.job = stage_vs_t1_worker_job(self.prepared, self.root / "job")
        self.worker_script = self.root / "fake_worker.py"
        self.worker_script.write_text("raise SystemExit(0)\n")
        self.python_launches = []
        self.python_launcher = self.root / "python-launcher"
        # A new executable shell script can stall before its first instruction
        # on macOS. Use the real interpreter through a symlink, and observe
        # successful Popen calls without changing the child's process lifecycle.
        self.python_launcher.symlink_to(sys.executable)
        original_popen = subprocess.Popen

        def observed_popen(*args, **kwargs):
            process = original_popen(*args, **kwargs)
            command = args[0] if args else kwargs.get("args", [])
            if isinstance(command, (list, tuple)) and "--job-dir" in command:
                job_dir = command[command.index("--job-dir") + 1]
                if Path(job_dir).parent == self.root:
                    self.python_launches.append("launched")
            return process

        observer = patch("vs_seg_t1_supervisor.subprocess.Popen", side_effect=observed_popen)
        observer.start()
        self.addCleanup(observer.stop)
        self.supervisor = self._make_supervisor()

    def _make_supervisor(self, *, max_rss_bytes=256 * 1024 * 1024,
                         rss_poll_interval_seconds=0.05):
        return VSWorkerSupervisor(
            python_executable=self.python_launcher,
            worker_script=self.worker_script,
            kcl_source=self.root / "kcl-source",
            weights_path=self.root / "weights.zip",
            max_rss_bytes=max_rss_bytes,
            rss_poll_interval_seconds=rss_poll_interval_seconds,
            timeout_seconds=2,
            terminate_grace_seconds=0.05,
        )

    def test_python_executable_symlink_is_preserved(self):
        python_symlink = self.root / "python-venv"
        python_symlink.symlink_to(self.python_launcher)
        supervisor = VSWorkerSupervisor(
            python_executable=python_symlink,
            worker_script=self.worker_script,
            kcl_source=self.root / "kcl-source",
            weights_path=self.root / "weights.zip",
            max_rss_bytes=256 * 1024 * 1024,
        )
        try:
            self.assertTrue(supervisor.python_executable.is_symlink())
            self.assertEqual(supervisor.python_executable, python_symlink)
        finally:
            supervisor.shutdown()

    def tearDown(self):
        self.supervisor.shutdown()
        self.temp_dir.cleanup()

    def test_successful_process_is_not_claimed_as_a_verified_candidate(self):
        handle = self.supervisor.start(self.job, case_token="case-a")

        outcome = handle.wait(timeout=3)

        self.assertEqual(outcome.status, "succeeded")
        self.assertEqual(outcome.exit_code, 0)
        self.assertTrue(self.supervisor.is_current(handle))
        self.assertFalse((self.job.job_dir / "mask.npy").exists())

    def test_cancelling_completed_success_invalidates_unverified_result(self):
        handle = self.supervisor.start(self.job, case_token="case-a")
        self.assertEqual(handle.wait(timeout=3).status, "succeeded")
        self.assertTrue(self.supervisor.is_current(handle))

        self.assertTrue(handle.cancel())

        self.assertFalse(self.supervisor.is_current(handle))
        self.assertEqual(handle.wait(timeout=0).status, "stale")

        self.supervisor.change_case("case-b")
        next_handle = self.supervisor.start(self.job, case_token="case-b")
        self.assertEqual(next_handle.wait(timeout=3).status, "succeeded")
        self.assertTrue(self.supervisor.is_current(next_handle))
        self.assertFalse(self.supervisor.is_current(handle))
        self.assertEqual(handle.wait(timeout=0).status, "stale")

    def test_nonzero_worker_exit_is_a_failure(self):
        self.worker_script.write_text("raise SystemExit(7)\n")
        handle = self.supervisor.start(self.job, case_token="case-a")

        outcome = handle.wait(timeout=3)

        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.exit_code, 7)
        self.assertEqual(outcome.failure_code, "worker_exit_nonzero")

    def test_missing_explicit_python_runtime_is_reported_without_fallback(self):
        self.python_launcher.unlink()
        handle = self.supervisor.start(self.job, case_token="case-a")

        outcome = handle.wait(timeout=3)

        self.assertEqual(outcome.status, "failed")
        self.assertIsNone(outcome.exit_code)
        self.assertEqual(outcome.failure_code, "worker_launch_failed")

    def test_process_group_rss_limit_stops_worker_before_success(self):
        self.supervisor.shutdown()
        self.supervisor = self._make_supervisor(
            max_rss_bytes=24 * 1024 * 1024, rss_poll_interval_seconds=0.02)
        finished = self.root / "rss-worker-finished"
        self.worker_script.write_text(
            "import time\n"
            "from pathlib import Path\n"
            "memory = bytearray(64 * 1024 * 1024)\n"
            "for offset in range(0, len(memory), 4096):\n"
            "    memory[offset] = 1\n"
            "time.sleep(0.3)\n"
            f"Path({str(finished)!r}).touch()\n")

        outcome = self.supervisor.start(self.job, case_token="case-a").wait(timeout=3)

        self.assertEqual(outcome.status, "resource_limited")
        self.assertEqual(outcome.failure_code, "rss_limit_exceeded")
        self.assertLess(outcome.exit_code, 0)
        self.assertGreater(outcome.peak_rss_bytes, 24 * 1024 * 1024)
        self.assertFalse(finished.exists(), "RSS-limited worker must not finish successfully")

    def test_rss_monitor_failure_stops_worker_fail_closed(self):
        self.worker_script.write_text("import time\ntime.sleep(5)\n")

        with patch.object(self.supervisor, "_sample_process_group_rss_bytes",
                          side_effect=RuntimeError("RSS monitor unavailable")):
            outcome = self.supervisor.start(self.job, case_token="case-a").wait(timeout=3)

        self.assertEqual(outcome.status, "resource_monitor_failed")
        self.assertEqual(outcome.failure_code, "rss_monitor_failed")
        self.assertLess(outcome.exit_code, 0)

    def test_exited_process_group_without_sample_is_not_reported_as_zero_rss(self):
        process = SimpleNamespace(pid=999999, poll=lambda: 0)
        ps_result = subprocess.CompletedProcess(
            args=["/bin/ps"], returncode=0, stdout="", stderr="")

        with patch("vs_seg_t1_supervisor.subprocess.run", return_value=ps_result):
            observed = self.supervisor._sample_process_group_rss_bytes(process)

        self.assertIsNone(observed)

    def test_timeout_stops_a_worker_that_keeps_running(self):
        started = self.root / "started"
        finished = self.root / "finished"
        self.worker_script.write_text(
            "from pathlib import Path\n"
            "import time\n"
            f"Path({str(started)!r}).touch()\n"
            "time.sleep(10)\n"
            f"Path({str(finished)!r}).touch()\n")
        clock_lock = threading.Lock()
        clock_now = [0.0]

        def controlled_clock():
            with clock_lock:
                return clock_now[0]

        self.supervisor._clock = controlled_clock
        self.supervisor.timeout_seconds = 2
        handle = self.supervisor.start(self.job, case_token="case-a")

        launch_deadline = time.monotonic() + 2
        while not started.exists() and time.monotonic() < launch_deadline:
            time.sleep(0.01)
        self.assertTrue(started.exists(), "fake worker must start before runtime timeout")
        with clock_lock:
            clock_now[0] = 3.0

        outcome = handle.wait(timeout=3)

        self.assertEqual(outcome.status, "timed_out")
        self.assertEqual(outcome.failure_code, "timeout")
        self.assertFalse(finished.exists())

    def test_expired_before_launch_does_not_start_worker(self):
        clock_lock = threading.Lock()
        clock_now = [0.0]

        def controlled_clock():
            with clock_lock:
                return clock_now[0]

        self.supervisor._clock = controlled_clock
        self.supervisor._process_slot.acquire()
        try:
            handle = self.supervisor.start(self.job, case_token="case-a")
            with clock_lock:
                clock_now[0] = self.supervisor.timeout_seconds + 1
        finally:
            self.supervisor._process_slot.release()

        outcome = handle.wait(timeout=3)
        self.assertEqual(outcome.status, "timed_out")
        self.assertEqual(outcome.failure_code, "timeout")
        self.assertFalse(self.python_launches)

    def test_wait_and_next_launch_hold_until_final_cleanup_finishes(self):
        second_job = stage_vs_t1_worker_job(self.prepared, self.root / "job-after-cleanup")
        cleanup_entered = threading.Event()
        release_cleanup = threading.Event()
        original_stop = self.supervisor._stop_process

        def held_cleanup(process, grace_seconds):
            cleanup_entered.set()
            release_cleanup.wait()
            return original_stop(process, grace_seconds)

        try:
            # This test controls cleanup order, not the real /bin/ps monitor latency.
            with (patch.object(self.supervisor, "_sample_process_group_rss_bytes", return_value=0),
                  patch.object(self.supervisor, "_stop_process", side_effect=held_cleanup)):
                first_handle = self.supervisor.start(self.job, case_token="case-a")
                self.assertTrue(cleanup_entered.wait(2),
                                "phase=before-cleanup: final cleanup must be reached; outcome=pending")
                second_handle = self.supervisor.start(second_job, case_token="case-a")
                with self.assertRaises(TimeoutError):
                    first_handle.wait(timeout=0.05)
                self.assertEqual(self.python_launches, ["launched"],
                                 "phase=cleanup-held: next worker must not launch")
                release_cleanup.set()
                first_outcome = first_handle.wait(timeout=3)
                second_outcome = second_handle.wait(timeout=3)
                self.assertEqual(first_outcome.status, "cancelled",
                                 f"phase=after-cleanup: first outcome={first_outcome}")
                self.assertEqual(second_outcome.status, "succeeded",
                                 f"phase=after-cleanup: second outcome={second_outcome}")
        finally:
            release_cleanup.set()

    def test_slow_rss_sample_cannot_starve_successful_process_poll(self):
        calls = [0]
        self.supervisor.rss_poll_interval_seconds = 0.001
        self.supervisor.timeout_seconds = 0.2
        self.supervisor._clock = lambda: calls[0] * 0.02
        completed = SimpleNamespace(pid=999999, poll=lambda: 0)

        def slow_sample(_process):
            calls[0] += 1
            time.sleep(0.01)  # Longer than the polling interval, within the logical deadline.
            return None     # An exited process group is not a fabricated zero-RSS sample.

        with (patch("vs_seg_t1_supervisor.subprocess.Popen", return_value=completed),
              patch.object(self.supervisor, "_sample_process_group_rss_bytes", side_effect=slow_sample),
              patch.object(self.supervisor, "_stop_process")):
            outcome = self.supervisor.start(self.job, case_token="case-a").wait(timeout=3)
        self.assertEqual(outcome.status, "succeeded")
        self.assertEqual(outcome.exit_code, 0)
        self.assertEqual(calls[0], 1)
        self.assertIsNone(outcome.peak_rss_bytes)

    def test_unconfirmed_cleanup_fails_closed_and_blocks_queued_launch(self):
        second_job = stage_vs_t1_worker_job(self.prepared, self.root / "job-after-failure")
        cleanup_entered = threading.Event()
        release_cleanup = threading.Event()

        def failed_cleanup(_process, _grace_seconds):
            cleanup_entered.set()
            if not release_cleanup.wait(2):
                raise RuntimeError("test cleanup gate expired")
            raise RuntimeError("worker group still exists")

        try:
            with (patch.object(self.supervisor, "_sample_process_group_rss_bytes", return_value=0),
                  patch.object(self.supervisor, "_stop_process", side_effect=failed_cleanup)):
                first_handle = self.supervisor.start(self.job, case_token="case-a")
                self.assertTrue(cleanup_entered.wait(2))
                second_handle = self.supervisor.start(second_job, case_token="case-a")
                release_cleanup.set()
                first_outcome = first_handle.wait(timeout=3)
                second_outcome = second_handle.wait(timeout=3)
        finally:
            release_cleanup.set()

        self.assertEqual(first_outcome.status, "failed")
        self.assertEqual(first_outcome.failure_code, "worker_cleanup_failed")
        self.assertNotEqual(second_outcome.status, "succeeded")
        self.assertEqual(self.python_launches, ["launched"])
        with self.assertRaises(RuntimeError):
            self.supervisor.start(second_job, case_token="case-a")

    def test_cleanup_error_cannot_publish_success(self):
        with patch.object(self.supervisor, "_stop_process",
                          side_effect=RuntimeError("worker group still exists")):
            outcome = self.supervisor.start(self.job, case_token="case-a").wait(timeout=3)

        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.failure_code, "worker_cleanup_failed")
        self.assertFalse(self.supervisor.is_current(self.supervisor._active))

    def test_stop_process_rejects_group_that_survives_kill_deadline(self):
        process = SimpleNamespace(pid=999999, poll=lambda: 0, wait=lambda timeout: 0)

        with (patch.object(self.supervisor, "_signal_process"),
              patch.object(self.supervisor, "_process_group_exists", return_value=True)):
            started = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, "did not stop after SIGKILL"):
                self.supervisor._stop_process(process, 0)

        self.assertLess(time.monotonic() - started, 2)

    def test_stop_process_does_not_signal_an_already_absent_group(self):
        process = SimpleNamespace(pid=999999, poll=lambda: 0, wait=lambda timeout: 0)

        with (patch.object(self.supervisor, "_signal_process") as signal_process,
              patch.object(self.supervisor, "_process_group_exists", return_value=False)):
            self.supervisor._stop_process(process, 0)

        signal_process.assert_not_called()

    def test_shutdown_waits_for_inflight_rss_sample_and_final_cleanup(self):
        sample_entered = threading.Event()
        release_sample = threading.Event()
        self.supervisor._clock = lambda: 0.0
        self.supervisor.timeout_seconds = 0.01

        def held_sample(_process):
            sample_entered.set()
            if not release_sample.wait(3):
                raise RuntimeError("test RSS gate expired")
            return 0

        try:
            with patch.object(self.supervisor, "_sample_process_group_rss_bytes",
                              side_effect=held_sample):
                handle = self.supervisor.start(self.job, case_token="case-a")
                self.assertTrue(sample_entered.wait(2))
                release_timer = threading.Timer(1.5, release_sample.set)
                release_timer.start()
                self.supervisor.shutdown(wait=True)
                self.assertTrue(handle._done.is_set(), "shutdown must confirm outcome")
                self.assertFalse(handle._thread.is_alive(), "shutdown must join cleanup")
        finally:
            release_sample.set()

    def test_cancellation_stops_the_active_worker(self):
        started = self.root / "cancel-started"
        finished = self.root / "cancel-finished"
        self.worker_script.write_text(
            "from pathlib import Path\n"
            "import time\n"
            f"Path({str(started)!r}).touch()\n"
            "time.sleep(10)\n"
            f"Path({str(finished)!r}).touch()\n")
        handle = self.supervisor.start(self.job, case_token="case-a")
        deadline = time.monotonic() + 2
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(started.exists(), "fake worker should have started")

        self.assertTrue(handle.cancel())
        outcome = handle.wait(timeout=3)
        time.sleep(0.1)

        self.assertEqual(outcome.status, "cancelled")
        self.assertFalse(finished.exists())
        self.assertFalse(self.supervisor.is_current(handle))

    def test_case_change_cancels_the_old_case_process(self):
        started = self.root / "case-change-started"
        finished = self.root / "case-change-finished"
        self.worker_script.write_text(
            "from pathlib import Path\n"
            "import time\n"
            f"Path({str(started)!r}).touch()\n"
            "time.sleep(10)\n"
            f"Path({str(finished)!r}).touch()\n")
        handle = self.supervisor.start(self.job, case_token="case-a")
        deadline = time.monotonic() + 2
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(started.exists(), "fake worker should have started")

        self.assertTrue(self.supervisor.change_case("case-b"))
        outcome = handle.wait(timeout=3)
        time.sleep(0.1)

        self.assertEqual(outcome.status, "stale")
        self.assertFalse(finished.exists())
        self.assertFalse(self.supervisor.is_current(handle))

    def test_completed_result_becomes_stale_before_the_caller_takes_it(self):
        self.worker_script.write_text("raise SystemExit(0)\n")
        handle = self.supervisor.start(self.job, case_token="case-a")
        self.assertEqual(handle.wait(timeout=3).status, "succeeded")

        self.supervisor.change_case("case-b")

        self.assertEqual(handle.wait(timeout=0).status, "stale")
        self.assertFalse(self.supervisor.is_current(handle))

    def test_starting_a_new_job_supersedes_the_previous_single_slot_job(self):
        second_job = stage_vs_t1_worker_job(self.prepared, self.root / "job-second")
        first_started = self.root / "first-started"
        first_finished = self.root / "first-finished"
        second_started = self.root / "second-started"
        self.worker_script.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "import time\n"
            "job = Path(sys.argv[sys.argv.index('--job-dir') + 1])\n"
            f"first_started = Path({str(first_started)!r})\n"
            f"first_finished = Path({str(first_finished)!r})\n"
            f"second_started = Path({str(second_started)!r})\n"
            "if job.name == 'job':\n"
            "    first_started.touch()\n"
            "    time.sleep(10)\n"
            "    first_finished.touch()\n"
            "else:\n"
            "    second_started.touch()\n")
        first_handle = self.supervisor.start(self.job, case_token="case-a")
        deadline = time.monotonic() + 2
        while not first_started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(first_started.exists(), "first fake worker should have started")
        self.python_launches.clear()

        second_handle = self.supervisor.start(second_job, case_token="case-a")

        self.assertEqual(first_handle.wait(timeout=3).status, "cancelled")
        self.assertEqual(second_handle.wait(timeout=3).status, "succeeded")
        self.assertTrue(second_started.exists())
        self.assertFalse(first_finished.exists())

    def test_expired_queued_job_is_not_started_late(self):
        second_job = stage_vs_t1_worker_job(self.prepared, self.root / "job-queued")
        first_started = self.root / "queue-first-started"
        second_started = self.root / "queue-second-started"
        self.worker_script.write_text(
            "from pathlib import Path\n"
            "import signal\n"
            "import sys\n"
            "import time\n"
            "job = Path(sys.argv[sys.argv.index('--job-dir') + 1])\n"
            f"first_started = Path({str(first_started)!r})\n"
            f"second_started = Path({str(second_started)!r})\n"
            "if job.name == 'job':\n"
            "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "    first_started.touch()\n"
            "    time.sleep(10)\n"
            "else:\n"
            "    second_started.touch()\n")
        self.supervisor.timeout_seconds = 1.0
        self.supervisor.terminate_grace_seconds = 1.5
        first_handle = self.supervisor.start(self.job, case_token="case-a")
        deadline = time.monotonic() + 2
        while not first_started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(first_started.exists(), "first fake worker should have started")
        self.python_launches.clear()
        self.supervisor.timeout_seconds = 0.01

        second_handle = self.supervisor.start(second_job, case_token="case-a")

        self.assertEqual(first_handle.wait(timeout=3).status, "cancelled")
        self.assertEqual(second_handle.wait(timeout=3).status, "timed_out")
        self.assertFalse(second_started.exists())
        self.assertFalse(self.python_launches)

    def test_shutdown_invalidates_a_completed_result(self):
        self.worker_script.write_text("raise SystemExit(0)\n")
        handle = self.supervisor.start(self.job, case_token="case-a")
        self.assertEqual(handle.wait(timeout=3).status, "succeeded")

        self.supervisor.shutdown()

        self.assertFalse(self.supervisor.is_current(handle))
        self.assertEqual(handle.wait(timeout=0).status, "stale")

    def test_cancellation_kills_worker_descendants_too(self):
        parent_started = self.root / "tree-parent-started"
        child_started = self.root / "tree-child-started"
        child_finished = self.root / "tree-child-finished"
        child_code = (
            "from pathlib import Path\n"
            "import signal\n"
            "import time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"Path({str(child_started)!r}).touch()\n"
            "time.sleep(0.5)\n"
            f"Path({str(child_finished)!r}).touch()\n")
        self.worker_script.write_text(
            "from pathlib import Path\n"
            "import signal\n"
            "import subprocess\n"
            "import sys\n"
            "import time\n"
            f"child_code = {child_code!r}\n"
            "subprocess.Popen([sys.executable, '-c', child_code])\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"Path({str(parent_started)!r}).touch()\n"
            "time.sleep(10)\n")
        self.supervisor.terminate_grace_seconds = 0.1
        handle = self.supervisor.start(self.job, case_token="case-a")
        deadline = time.monotonic() + 2
        while (not parent_started.exists() or not child_started.exists()) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(parent_started.exists(), "fake worker parent should have started")
        self.assertTrue(child_started.exists(), "fake worker child should have started")

        self.assertTrue(handle.cancel())
        self.assertEqual(handle.wait(timeout=3).status, "cancelled")
        time.sleep(0.6)

        self.assertFalse(child_finished.exists(), "cancelled worker descendants must not keep running")

    def test_successful_worker_does_not_leave_descendants_running(self):
        child_started = self.root / "success-tree-child-started"
        child_finished = self.root / "success-tree-child-finished"
        child_code = (
            "from pathlib import Path\n"
            "import signal\n"
            "import time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"Path({str(child_started)!r}).touch()\n"
            "time.sleep(0.5)\n"
            f"Path({str(child_finished)!r}).touch()\n")
        self.worker_script.write_text(
            "import subprocess\n"
            "import sys\n"
            "import time\n"
            "from pathlib import Path\n"
            f"child_code = {child_code!r}\n"
            "subprocess.Popen([sys.executable, '-c', child_code])\n"
            f"deadline = time.monotonic() + 1.0\n"
            f"while not Path({str(child_started)!r}).exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.01)\n")
        self.supervisor.terminate_grace_seconds = 0.1

        handle = self.supervisor.start(self.job, case_token="case-a")
        outcome = handle.wait(timeout=3)
        deadline = time.monotonic() + 2
        while not child_started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(child_started.exists(), "fake worker descendant should have started")
        time.sleep(0.6)

        self.assertEqual(outcome.status, "succeeded")
        self.assertFalse(child_finished.exists(), "successful worker descendants must not leak")


if __name__ == "__main__":
    unittest.main()
