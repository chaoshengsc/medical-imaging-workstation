"""Qt-free parent-side lifecycle control for the isolated VS-Seg worker."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from vs_seg_t1_worker import StagedVSWorkerJob


@dataclass(frozen=True)
class VSWorkerOutcome:
    """Process status only; successful exit is not a verified segmentation."""

    job_id: str
    status: str
    exit_code: int | None = None
    failure_code: str | None = None
    peak_rss_bytes: int | None = None


class VSWorkerHandle:
    def __init__(self, supervisor, staged_job, case_token, generation):
        self._supervisor = supervisor
        self.staged_job = staged_job
        self.case_token = case_token
        self.generation = generation
        self.job_id = staged_job.request["job_id"]
        self._done = threading.Event()
        self._outcome = None
        self._process = None
        self._thread = None
        self._cancel_event = threading.Event()
        self._cancel_reason = None
        self._peak_rss_bytes = None
        self._deadline = supervisor._clock() + supervisor.timeout_seconds
        self._terminate_grace_seconds = supervisor.terminate_grace_seconds

    def cancel(self):
        return self._supervisor.cancel(self)

    def wait(self, timeout=None):
        if not self._done.wait(timeout):
            raise TimeoutError("VS-Seg worker has not completed")
        with self._supervisor._lock:
            outcome = self._outcome
            if outcome.status == "succeeded" and not self._supervisor._is_current_locked(self):
                return VSWorkerOutcome(self.job_id, "stale", outcome.exit_code,
                                       outcome.failure_code, outcome.peak_rss_bytes)
            return outcome


class VSWorkerSupervisor:
    """Launch one fixed-protocol worker in an explicitly selected Python env.

    ``case_token`` is an opaque in-memory generation token. Callers should use
    a random/non-PHI token and must still recheck ``is_current`` immediately
    before passing a completed job to the protocol verifier. RSS is sampled
    for the isolated POSIX process group; it is a stop monitor, not a hard OS
    memory limit, and can overshoot between samples.
    """

    def __init__(self, *, python_executable, kcl_source, weights_path, max_rss_bytes,
                 worker_script=None, working_directory=None, timeout_seconds=900.0,
                 terminate_grace_seconds=2.0, rss_poll_interval_seconds=0.5):
        self.python_executable = self._absolute_path(
            python_executable, "python_executable", resolve_symlinks=False)
        self.worker_script = self._absolute_path(
            worker_script or Path(__file__).with_name("vs_seg_t1_worker.py"), "worker_script")
        self.kcl_source = self._absolute_path(kcl_source, "kcl_source")
        self.weights_path = self._absolute_path(weights_path, "weights_path")
        self.working_directory = self._absolute_path(
            working_directory or Path(__file__).parent, "working_directory")
        if not 0 < float(timeout_seconds) <= 3600:
            raise ValueError("timeout_seconds must be in (0, 3600]")
        if not 0 <= float(terminate_grace_seconds) <= 30:
            raise ValueError("terminate_grace_seconds must be in [0, 30]")
        if isinstance(max_rss_bytes, bool) or not isinstance(max_rss_bytes, int) or max_rss_bytes <= 0:
            raise ValueError("max_rss_bytes must be a positive integer")
        if os.name != "posix":
            raise RuntimeError("process-group RSS monitoring requires POSIX")
        if not 0 < float(rss_poll_interval_seconds) <= 5:
            raise ValueError("rss_poll_interval_seconds must be in (0, 5]")
        self.timeout_seconds = float(timeout_seconds)
        self.terminate_grace_seconds = float(terminate_grace_seconds)
        self.max_rss_bytes = max_rss_bytes
        self.rss_poll_interval_seconds = float(rss_poll_interval_seconds)
        self._clock = time.monotonic
        self._lock = threading.RLock()
        self._process_slot = threading.Lock()
        self._generation = 0
        self._case_token = None
        self._active = None
        self._closed = False
        self._handles = set()

    @staticmethod
    def _absolute_path(value, name, *, resolve_symlinks=True):
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError(f"{name} must be an absolute path")
        return path.resolve() if resolve_symlinks else path.absolute()

    def start(self, staged_job: StagedVSWorkerJob, *, case_token):
        """Start a supervised worker job, superseding any currently active job.

        Note on shared supervisor semantics: if an active job is still in flight
        when ``start()`` is called, ``start()`` does NOT reject the new job; it
        cancels/invalidates the previous job (recording ``'stale'`` when
        ``case_token`` changed, or ``'cancelled'`` when ``case_token`` is the
        same), signals its process group with ``SIGTERM``, increments the
        generation counter, and schedules the new job.
        """
        if not isinstance(staged_job, StagedVSWorkerJob):
            raise TypeError("staged_job must be a StagedVSWorkerJob")
        if not isinstance(case_token, str) or not case_token:
            raise ValueError("case_token must be a non-empty opaque string")
        process_to_stop = None
        with self._lock:
            if self._closed:
                raise RuntimeError("VS-Seg worker supervisor is shut down")
            previous = self._active
            if previous is not None and previous._outcome is None:
                reason = "stale" if previous.case_token != case_token else "cancelled"
                self._request_cancel_locked(previous, reason)
                process_to_stop = previous._process
            self._generation += 1
            handle = VSWorkerHandle(self, staged_job, case_token, self._generation)
            self._case_token = case_token
            self._active = handle
            self._handles.add(handle)
            handle._thread = threading.Thread(
                target=self._run, args=(handle,), name="vs-seg-worker", daemon=True)
        if process_to_stop is not None:
            self._signal_process(process_to_stop, "SIGTERM")
        with self._lock:
            if self._closed or self._active is not handle:
                self._finish_locked(handle, "cancelled")
                self._handles.discard(handle)
            else:
                handle._thread.start()
            return handle

    def _is_current_locked(self, handle):
        return (not self._closed and self._active is handle
                and self._generation == handle.generation
                and self._case_token == handle.case_token and handle._cancel_reason is None)

    def is_current(self, handle):
        with self._lock:
            return self._is_current_locked(handle)

    @staticmethod
    def _request_cancel_locked(handle, reason):
        if handle._outcome is not None or handle._cancel_reason is not None:
            return False
        handle._cancel_reason = reason
        handle._cancel_event.set()
        return True

    @staticmethod
    def _signal_process(process, signal_name):
        try:
            if os.name == "posix":
                import signal
                os.killpg(process.pid, getattr(signal, signal_name))
            else:
                if process.poll() is None:
                    if signal_name == "SIGTERM":
                        process.terminate()
                    else:
                        process.kill()
                return
        except (ProcessLookupError, PermissionError, OSError):
            if process.poll() is not None:
                return
            try:
                if signal_name == "SIGTERM":
                    process.terminate()
                else:
                    process.kill()
            except OSError:
                pass

    @staticmethod
    def _process_group_exists(process):
        if os.name != "posix":
            return process.poll() is None
        try:
            os.killpg(process.pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def _sample_process_group_rss_bytes(self, process) -> int | None:
        result = subprocess.run(
            ["/bin/ps", "-axo", "pgid=,rss="], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, check=True, timeout=2.0)
        total_kib = 0
        found = False
        for line in result.stdout.splitlines():
            columns = line.split()
            if len(columns) != 2:
                raise RuntimeError("RSS monitor returned an invalid process row")
            try:
                process_group_id, resident_kib = map(int, columns)
            except ValueError as exc:
                raise RuntimeError("RSS monitor returned non-integer values") from exc
            if resident_kib < 0:
                raise RuntimeError("RSS monitor returned a negative size")
            if process_group_id == process.pid:
                found = True
                total_kib += resident_kib
        if not found:
            if process.poll() is None:
                raise RuntimeError("worker process group is missing from RSS sample")
            return None
        return total_kib * 1024

    def _stop_process(self, process, grace_seconds):
        if process.poll() is not None and not self._process_group_exists(process):
            return
        deadline = time.monotonic() + grace_seconds
        if self._process_group_exists(process):
            self._signal_process(process, "SIGTERM")
        try:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
        # The leader may already be reaped while a descendant remains in its
        # process group. Give it the same grace interval before killing the
        # group; waiting on the leader alone cannot detect that condition.
        while (os.name == "posix" and self._process_group_exists(process)
               and time.monotonic() < deadline):
            time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
        # Also kill the process group after a successful leader exit so a
        # worker child cannot keep mutating the job directory after success.
        if process.poll() is not None and not self._process_group_exists(process):
            return
        if self._process_group_exists(process):
            self._signal_process(process, "SIGKILL")
        kill_deadline = time.monotonic() + 1.0
        while time.monotonic() < kill_deadline:
            if process.poll() is not None and not self._process_group_exists(process):
                return
            time.sleep(min(0.02, max(0.0, kill_deadline - time.monotonic())))
        if process.poll() is None or self._process_group_exists(process):
            raise RuntimeError("worker process group did not stop after SIGKILL")

    def cancel(self, handle=None):
        process = None
        with self._lock:
            handle = self._active if handle is None else handle
            if (handle is None or handle is not self._active
                    or not self._is_current_locked(handle)):
                return False
            if handle._outcome is not None:
                if handle._outcome.status != "succeeded":
                    return False
                # A process can succeed before the caller verifies its
                # result. Cancellation in that interval invalidates success.
                self._generation += 1
                return True
            if not self._request_cancel_locked(handle, "cancelled"):
                return False
            self._generation += 1
            process = handle._process
        if process is not None:
            self._signal_process(process, "SIGTERM")
        return True

    def change_case(self, case_token):
        if case_token is not None and (not isinstance(case_token, str) or not case_token):
            raise ValueError("case_token must be None or a non-empty opaque string")
        process = None
        with self._lock:
            if case_token == self._case_token:
                return False
            self._case_token = case_token
            self._generation += 1
            handle = self._active
            if handle is not None and handle.case_token != case_token:
                if self._request_cancel_locked(handle, "stale"):
                    process = handle._process
        if process is not None:
            self._signal_process(process, "SIGTERM")
        return True

    def _command(self, handle):
        return [
            str(self.python_executable), str(self.worker_script),
            "--job-dir", str(handle.staged_job.job_dir),
            "--kcl-source", str(self.kcl_source),
            "--weights", str(self.weights_path),
        ]

    def _run(self, handle):
        process = None
        status = "failed"
        exit_code = None
        failure_code = "supervisor_error"
        with self._process_slot:
            try:
                with self._lock:
                    if self._closed or not self._is_current_locked(handle):
                        status = "cancelled"
                        failure_code = None
                        return
                    if self._clock() >= handle._deadline:
                        self._request_cancel_locked(handle, "timed_out")
                        status = "timed_out"
                        failure_code = "timeout"
                        return
                env = os.environ.copy()
                env.pop("PYTHONPATH", None)
                env.pop("PYTHONHOME", None)
                env["PYTHONNOUSERSITE"] = "1"
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                process = subprocess.Popen(
                    self._command(handle), cwd=str(self.working_directory), env=env,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, shell=False, close_fds=True,
                    start_new_session=(os.name == "posix"))
                with self._lock:
                    handle._process = process
                next_rss_sample = time.monotonic()
                while True:
                    with self._lock:
                        stop_reason = handle._cancel_reason
                        if stop_reason is None and not self._is_current_locked(handle):
                            self._request_cancel_locked(handle, "stale")
                            stop_reason = handle._cancel_reason
                    remaining = handle._deadline - self._clock()
                    if stop_reason is None and remaining <= 0:
                        with self._lock:
                            self._request_cancel_locked(handle, "timed_out")
                            stop_reason = handle._cancel_reason
                    if stop_reason is not None:
                        status = stop_reason
                        exit_code = process.poll()
                        failure_code = None
                        return
                    now = time.monotonic()
                    if now >= next_rss_sample:
                        try:
                            rss_bytes = self._sample_process_group_rss_bytes(process)
                        except Exception:
                            with self._lock:
                                self._request_cancel_locked(handle, "resource_monitor_failed")
                            continue
                        if rss_bytes is not None and rss_bytes < 0:
                            with self._lock:
                                self._request_cancel_locked(handle, "resource_monitor_failed")
                            continue
                        with self._lock:
                            if (rss_bytes is not None
                                    and (handle._peak_rss_bytes is None
                                         or rss_bytes > handle._peak_rss_bytes)):
                                handle._peak_rss_bytes = rss_bytes
                            if (rss_bytes is not None
                                    and rss_bytes >= self.max_rss_bytes):
                                self._request_cancel_locked(handle, "resource_limited")
                        # A slow OS sample must not make another sample immediately
                        # due and starve process.poll() until the job deadline.
                        next_rss_sample = time.monotonic() + self.rss_poll_interval_seconds
                        with self._lock:
                            if handle._cancel_reason is not None:
                                continue
                        if self._clock() >= handle._deadline:
                            continue
                    exit_code = process.poll()
                    if exit_code is not None:
                        status = "succeeded" if exit_code == 0 else "failed"
                        failure_code = None if exit_code == 0 else "worker_exit_nonzero"
                        return
                    until_sample = max(0.0, next_rss_sample - time.monotonic())
                    handle._cancel_event.wait(min(0.05, remaining, until_sample))
            except OSError:
                status = "failed"
                exit_code = None
                failure_code = "worker_launch_failed" if process is None else "supervisor_error"
            except Exception:
                status = "failed"
                exit_code = None
                failure_code = "supervisor_error"
            finally:
                if process is not None:
                    try:
                        self._stop_process(process, handle._terminate_grace_seconds)
                        if exit_code is None:
                            exit_code = process.poll()
                    except Exception:
                        status = "failed"
                        exit_code = process.poll()
                        failure_code = "worker_cleanup_failed"
                        # An unconfirmed group may still run. Refuse queued launches.
                        with self._lock:
                            self._closed = True
                with self._lock:
                    handle._process = None
                    self._finish_locked(handle, status, exit_code, failure_code)
                    self._handles.discard(handle)

    def _finish_locked(self, handle, status, exit_code=None, failure_code=None):
        if handle._outcome is not None:
            return handle._outcome
        if failure_code == "worker_cleanup_failed":
            status = "failed"
        elif handle._cancel_reason is not None:
            status = handle._cancel_reason
            if status == "timed_out":
                failure_code = "timeout"
            elif status == "resource_limited":
                failure_code = "rss_limit_exceeded"
            elif status == "resource_monitor_failed":
                failure_code = "rss_monitor_failed"
        elif not self._is_current_locked(handle):
            status = "stale"
        handle._outcome = VSWorkerOutcome(handle.job_id, status, exit_code, failure_code,
                                          handle._peak_rss_bytes)
        handle._done.set()
        return handle._outcome

    def _finish(self, handle, status, exit_code=None, failure_code=None):
        with self._lock:
            return self._finish_locked(handle, status, exit_code, failure_code)

    def shutdown(self, *, wait=True):
        process = None
        with self._lock:
            self._closed = True
            handles = tuple(self._handles)
            if self._active is not None:
                if self._active._outcome is None:
                    self._request_cancel_locked(self._active, "cancelled")
                    process = self._active._process
                self._generation += 1
                self._active = None
                self._case_token = None
        if process is not None:
            self._signal_process(process, "SIGTERM")
        if wait:
            for handle in handles:
                # RSS sampling can spend 2s in /bin/ps before cancellation is
                # observed; group termination then has grace plus 1s to settle.
                deadline = time.monotonic() + 3.5 + handle._terminate_grace_seconds
                if not handle._done.wait(max(0.0, deadline - time.monotonic())):
                    raise TimeoutError("VS-Seg worker did not finish during shutdown")
                if handle._thread is not None and handle._thread.ident is not None:
                    handle._thread.join(max(0.0, deadline - time.monotonic()))
                    if handle._thread.is_alive():
                        raise TimeoutError("VS-Seg worker cleanup did not finish during shutdown")


__all__ = ["VSWorkerOutcome", "VSWorkerHandle", "VSWorkerSupervisor"]
