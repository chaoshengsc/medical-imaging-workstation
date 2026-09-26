"""Fake workers and small tensors only: never open the real ZIP/session/model."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import numpy as np

SCRIPT = Path(__file__).resolve().parents[1] / "experiments/raidionics_cpu_patch_probe.py"
SPEC = importlib.util.spec_from_file_location("raidionics_cpu_patch_probe", SCRIPT)
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)


def valid_result(job, pid):
    return {
        "status": probe.SUCCESS,
        "nonce": job["nonce"],
        "worker_pid": pid,
        "worker_pgid": pid,
        "zip_sha256": probe.ZIP_SHA256,
        "zip_size": probe.ZIP_SIZE,
        "model_sha256": probe.MODEL_SHA256,
        "model_size": probe.MODEL_SIZE,
        "official_published_zip_digest": None,
        "forward_count": 1,
        "requested_outputs": ["conv3d_36"],
        "providers": ["CPUExecutionProvider"],
        "python_path": job["python"],
        "platform_machine": probe.platform.machine(),
        "session_options": {
            "intra_op_num_threads": 1,
            "inter_op_num_threads": 1,
            "execution_mode": "ORT_SEQUENTIAL",
        },
        "input": {
            "name": "input",
            "shape": list(probe.INPUT_SHAPE),
            "dtype": "float32",
            "c_contiguous": True,
            "sha256": probe.INPUT_SHA256,
        },
        "versions": {"numpy": "fake-test", "onnxruntime": probe.ORT_VERSION},
        "session_seconds": 0.001,
        "forward_seconds": 0.001,
        "validation_seconds": 0.001,
        "worker_full_wall_seconds": 0.1,
        "output": {
            "name": "conv3d_36",
            "shape": list(probe.OUTPUT_SHAPE),
            "dtype": "float32",
            "element_count": 8192000,
            "all_finite": True,
            "sha256": "c" * 64,
            "minimum": 0.25,
            "maximum": 0.75,
            "max_channel_sum_error": 0.0,
        },
        "output_metadata": [
            {
                "name": "conv3d_36",
                "shape": ["dynamic_batch", 160, 160, 160, 2],
                "type": "tensor(float)",
            }
        ],
    }


def fake_command(mode):
    template = valid_result({"nonce": "template", "python": sys.executable}, 1)
    script = r"""
import json, os, pathlib, signal, subprocess, sys, time
jobpath = pathlib.Path(sys.argv[1])
mode = sys.argv[2]
root = jobpath.parent
job = json.loads(jobpath.read_text())
(root/'ready.json').write_text(json.dumps({'nonce':job['nonce'], 'pid':os.getpid(), 'pgid':os.getpgrp()}))
message = sys.stdin.readline()
if message != 'GO ' + job['nonce'] + '\n':
    raise SystemExit(8)
(root/'go_seen.json').write_text('{}')
result = json.loads(sys.argv[3])
result.update(nonce=job['nonce'], worker_pid=os.getpid(), worker_pgid=os.getpgrp(), python_path=job['python'])
if mode == 'hang':
    time.sleep(30)
if mode in ('child', 'child_hang'):
    child = subprocess.Popen([sys.executable, '-c', 'import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(30)'])
    (root/'child_pid.json').write_text(json.dumps({'pid':child.pid}))
    if mode == 'child_hang':
        time.sleep(30)
if mode == 'wrong_nonce':
    result['nonce'] = 'forged'
if mode == 'wrong_provider':
    result['providers'] = ['CUDAExecutionProvider']
if mode == 'partial':
    result = {'status':result['status'], 'nonce':job['nonce']}
if mode == 'truncated':
    (root/'result.json').write_text('{')
elif mode != 'missing':
    (root/'result.json').write_text(json.dumps(result))
time.sleep(0.12)
raise SystemExit(3 if mode == 'nonzero' else 0)
"""
    # The raw script needs a literal backslash-n in Python's comparison string.
    script = script.replace("'\\\\n'", "'\\n'")
    return lambda job_path: [
        sys.executable,
        "-c",
        script,
        str(job_path),
        mode,
        json.dumps(template),
    ]


class SupervisorTests(unittest.TestCase):
    def run_fake(
        self, mode="good", *, sampler=None, sampler_factory=None, timeout=2.5, rss_limit=1024**3
    ):
        with tempfile.TemporaryDirectory() as directory:
            run_dir = Path(directory) / "fresh"
            outcome = probe.supervise(
                zip_path=Path(directory) / "not_a_model.zip",
                run_dir=run_dir,
                python=sys.executable,
                timeout=timeout,
                rss_limit=rss_limit,
                interval=0.025,
                sampler=(sampler_factory(run_dir) if sampler_factory else sampler)
                or (lambda pgid, timeout: 1024),
                command_factory=fake_command(mode),
            )
            files = {p.name: p.read_text() for p in run_dir.iterdir() if p.is_file()}
            return outcome, files

    def assert_clean(self, outcome):
        self.assertTrue(outcome["cleanup"]["process_group_absent"], outcome)
        self.assertTrue(outcome["cleanup"]["leader_reaped"], outcome)

    def test_success_requires_guard_samples_and_verified_result(self):
        result, files = self.run_fake()
        self.assertEqual(result["status"], probe.SUCCESS, result)
        self.assertTrue(result["go_sent"])
        self.assertGreaterEqual(result["rss_sample_count"], 2)
        self.assertNotEqual(result["worker_pgid"], result["parent_pgid"])
        self.assertIn("go_seen.json", files)
        self.assert_clean(result)

    def test_real_ps_sampler_observes_isolated_fake_group(self):
        result, _ = self.run_fake(sampler=probe.sample_rss)
        self.assertEqual(result["status"], probe.SUCCESS, result)
        self.assertGreater(result["peak_group_rss_bytes"], 0)
        self.assert_clean(result)

    def test_monitor_failure_before_go_stops_worker(self):
        def broken(pgid, timeout):
            raise RuntimeError("known-bad monitor")

        result, files = self.run_fake(sampler=broken)
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["go_sent"])
        self.assertNotIn("go_seen.json", files)
        self.assert_clean(result)

    def test_empty_sample_before_go_stops_worker(self):
        result, files = self.run_fake(sampler=lambda pgid, timeout: None)
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["go_sent"])
        self.assertNotIn("go_seen.json", files)
        self.assert_clean(result)

    def test_first_sample_over_stop_line_prevents_go(self):
        result, files = self.run_fake(sampler=lambda pgid, timeout: 4096, rss_limit=2048)
        self.assertEqual(result["status"], "resource_limited")
        self.assertFalse(result["go_sent"])
        self.assertNotIn("go_seen.json", files)
        self.assert_clean(result)

    def test_continued_monitoring_catches_overshoot(self):
        def factory(run_dir):
            return lambda pgid, timeout: 8192 if (run_dir / "go_seen.json").exists() else 1024

        result, _ = self.run_fake("hang", sampler_factory=factory, rss_limit=4096)
        self.assertEqual(result["status"], "resource_limited")
        self.assertTrue(result["go_sent"])
        self.assertGreaterEqual(result["rss_sample_count"], 3)
        self.assert_clean(result)

    def test_stop_line_equality_is_rejected(self):
        result, _ = self.run_fake(sampler=lambda pgid, timeout: 2048, rss_limit=2048)
        self.assertEqual(result["status"], "resource_limited")
        self.assertFalse(result["go_sent"])
        self.assert_clean(result)

    def test_continued_monitor_failure_cleans_running_worker(self):
        def factory(run_dir):
            def sampler(pgid, timeout):
                if (run_dir / "go_seen.json").exists():
                    raise RuntimeError("lost monitor after GO")
                return 1024

            return sampler

        result, _ = self.run_fake("hang", sampler_factory=factory)
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(result["go_sent"])
        self.assert_clean(result)

    def test_timeout_cleans_group(self):
        result, _ = self.run_fake("hang", timeout=0.3)
        self.assertEqual(result["status"], "time_out")
        self.assert_clean(result)

    def test_keyboard_cancel_cleans_group(self):
        def interrupt(pgid, timeout):
            raise KeyboardInterrupt

        result, _ = self.run_fake(sampler=interrupt)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("cancelled", result["error"])
        self.assert_clean(result)

    def test_actual_sigterm_to_cli_cleans_worker_and_descendant(self):
        harness = r"""
import importlib.util, json, pathlib, sys
spec = importlib.util.spec_from_file_location('probe', sys.argv[1])
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)
root = pathlib.Path(sys.argv[2])
command = json.loads(sys.argv[3])
p.FIXED_ZIP = root / 'fake-never-read.zip'
real_paths = p.approved_run_dir
p.approved_run_dir = lambda value: real_paths(value, root=root)
real_supervise = p.supervise
def fake_supervise(**kwargs):
    return real_supervise(**kwargs, timeout=5, interval=.025,
        sampler=lambda pgid, timeout: 1024,
        command_factory=lambda job: command[:3] + [str(job)] + command[4:])
p.supervise = fake_supervise
raise SystemExit(p.main(['--zip', str(p.FIXED_ZIP), '--run-dir', str(root/'run'), '--python', sys.executable]))
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            command = fake_command("child_hang")(root / "unused-job.json")
            process = subprocess.Popen(
                [sys.executable, "-c", harness, str(SCRIPT), str(root), json.dumps(command)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            pgid = None
            try:
                deadline = time.monotonic() + 3
                while not (root / "run/child_pid.json").exists():
                    if process.poll() is not None or time.monotonic() >= deadline:
                        self.fail("fake CLI did not reach guarded child creation")
                    time.sleep(0.01)
                ready = json.loads((root / "run/ready.json").read_text())
                pgid = ready["pgid"]
                child = json.loads((root / "run/child_pid.json").read_text())["pid"]
                os.kill(process.pid, signal.SIGTERM)
                stdout, stderr = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 2, stdout + stderr)
                result = json.loads((root / "run/supervisor.json").read_text())
                self.assertEqual(result["status"], "blocked", result)
                self.assertTrue(result["go_sent"])
                self.assert_clean(result)
                for pid in (ready["pid"], child):
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=2)
                if pgid is not None and probe.group_exists(pgid):
                    os.killpg(pgid, signal.SIGKILL)

    def test_nonzero_or_forged_partial_result_rejected(self):
        for mode in ("nonzero", "missing", "truncated", "partial", "wrong_nonce", "wrong_provider"):
            with self.subTest(mode=mode):
                result, _ = self.run_fake(mode)
                self.assertEqual(result["status"], "runtime_failure", result)
                self.assert_clean(result)

    def test_leader_exit_still_cleans_child(self):
        result, files = self.run_fake("child")
        self.assertEqual(result["status"], probe.SUCCESS, result)
        self.assertIn("child_pid.json", files)
        self.assert_clean(result)
        child = json.loads(files["child_pid.json"])["pid"]
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_fresh_run_dir_no_overwrite(self):
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(FileExistsError):
            probe.supervise(zip_path=Path("unused"), run_dir=Path(directory), python=sys.executable)

    def test_cleanup_failure_cannot_pass(self):
        actual = probe.cleanup_group

        def fail(process):
            result = actual(process)
            result["process_group_absent"] = False
            return result

        with patch.object(probe, "cleanup_group", side_effect=fail):
            result, _ = self.run_fake()
        self.assertEqual(result["status"], "blocked")
        self.assertIn("cleanup", result["error"])

    def test_budget_covers_cleanup_and_result_acceptance(self):
        original = probe.cleanup_group

        def slow_cleanup(process):
            result = original(process)
            probe.time.sleep(0.4)
            return result

        with patch.object(probe, "cleanup_group", side_effect=slow_cleanup):
            result, _ = self.run_fake(timeout=0.4)
        self.assertEqual(result["status"], "time_out")
        self.assertNotIn("result", result)
        self.assert_clean(result)


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.job = {"nonce": "abc", "python": sys.executable}
        self.result = valid_result(self.job, 12345)

    def test_known_good_result_and_dynamic_batch(self):
        probe.verify_result(self.result, self.job, 12345)
        for batch in (1, None, "arbitrary_symbol"):
            self.assertTrue(
                probe.metadata_shape_matches([batch, 160, 160, 160, 2], probe.OUTPUT_SHAPE)
            )
        self.assertFalse(probe.metadata_shape_matches([2, 160, 160, 160, 2], probe.OUTPUT_SHAPE))

    def test_cancel_signal_handlers_are_scoped_and_restored(self):
        saved = {
            sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
        }
        with probe.scoped_cancel_signals():
            outer = signal.getsignal(signal.SIGTERM)
            self.assertNotEqual(outer, saved[signal.SIGTERM])
            with probe.scoped_cancel_signals(ignore=True):
                for sig in saved:
                    self.assertEqual(signal.getsignal(sig), signal.SIG_IGN)
            self.assertEqual(signal.getsignal(signal.SIGTERM), outer)
        self.assertEqual({sig: signal.getsignal(sig) for sig in saved}, saved)

    def test_forged_contracts_rejected(self):
        edits = (
            ("nonce", "forged"),
            ("model_sha256", "0" * 64),
            ("providers", []),
            ("status", "succeeded"),
            ("forward_count", 2),
            ("forward_count", True),
            ("requested_outputs", ["conv3d_35"]),
            ("input", {**self.result["input"], "sha256": "0" * 64}),
            ("output", {**self.result["output"], "shape": [1, 160, 160, 160, 1]}),
            ("output", {**self.result["output"], "element_count": 1}),
            ("output", {**self.result["output"], "maximum": float("nan")}),
            ("session_seconds", -1),
            ("worker_full_wall_seconds", 0),
        )
        for key, value in edits:
            with self.subTest(key=key), self.assertRaises(ValueError):
                result = deepcopy(self.result)
                result[key] = value
                probe.verify_result(result, self.job, 12345)

    def test_probability_array_without_shape_or_dtype_coercion(self):
        good = np.empty((1, 2, 3, 4, 2), dtype=np.float32)
        good[..., 0] = 0.25
        good[..., 1] = 0.75
        summary = probe.validate_probabilities(good, expected_shape=good.shape)
        self.assertEqual(summary["max_channel_sum_error"], 0)
        with self.assertRaises(ValueError):
            probe.validate_probabilities(good)  # Actual worker contract still requires 160^3.
        bad_arrays = [good.astype(np.float64), good[..., :1]]
        for value in (float("nan"), float("inf"), -0.1, 1.1, 0.5):
            bad = good.copy()
            bad.flat[0] = value
            bad_arrays.append(bad)
        for bad in bad_arrays:
            with self.subTest(dtype=bad.dtype), self.assertRaises(ValueError):
                probe.validate_probabilities(bad, expected_shape=good.shape)

    def test_rss_parser_requires_actual_leader_and_all_rows_valid(self):
        self.assertEqual(probe.parse_rss("42 42 123\n43 42 45\n99 99 9\n", 42), 168 * 1024)
        for text in ("", "1 1 12\n", "43 42 1\n", "42 42 -1\n", "42 42 x\n", "42 42 1 extra\n"):
            with self.subTest(text=text), self.assertRaises(RuntimeError):
                probe.parse_rss(text, 42)

    def test_python_symlink_spelling_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            linked = Path(directory) / "selected-python"
            linked.symlink_to(sys.executable)
            self.assertEqual(probe.absolute_python(linked), str(linked))
            self.assertNotEqual(probe.absolute_python(linked), str(linked.resolve()))

    def test_run_directory_rejects_escape_symlinks_and_stale_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            root = base / "artifacts"
            root.mkdir()
            self.assertEqual(probe.approved_run_dir(root / "fresh", root), root / "fresh")
            alias = root / "alias"
            alias.symlink_to(root, target_is_directory=True)
            for path in (root / ".." / "escape", root, alias / "new", root / "missing" / "new"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    probe.approved_run_dir(path, root)

    def test_oversized_and_symlink_results_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            path.write_text(" " * (64 * 1024 + 1))
            with self.assertRaises(ValueError):
                probe.read_small_json(path)
            linked = Path(directory) / "linked.json"
            linked.symlink_to(path)
            with self.assertRaises(ValueError):
                probe.read_small_json(linked)

    def test_hidden_worker_without_go_cannot_read_asset_or_import_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = root / "job.json"
            job.write_text(
                json.dumps(
                    {
                        "nonce": "no-go",
                        "zip": str(probe.FIXED_ZIP),
                        "protocol": 1,
                        "input_sha256": probe.INPUT_SHA256,
                    }
                )
            )
            completed = subprocess.run(
                [sys.executable, str(SCRIPT), "--hidden-worker", str(job)],
                input="",
                capture_output=True,
                text=True,
                timeout=2,
            )
            self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
            result = json.loads((root / "result.json").read_text())
            self.assertEqual(result["status"], "blocked")
            self.assertNotIn("versions", result)
            self.assertNotIn("model_sha256", result)
            self.assertFalse((root / "model.onnx").exists())

    def test_small_fake_zip_streams_only_selected_member(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "fake.zip"
            data = b"small synthetic bytes, not an ONNX model"
            with zipfile.ZipFile(archive, "w") as zipped:
                zipped.writestr(probe.MODEL_MEMBER, data)
                zipped.writestr("../outside", b"must not extract")
            with patch.multiple(
                probe,
                ZIP_SIZE=archive.stat().st_size,
                ZIP_SHA256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                MODEL_SIZE=len(data),
                MODEL_SHA256=hashlib.sha256(data).hexdigest(),
            ):
                model = probe.stage_model(archive, root)
            self.assertEqual(model.read_bytes(), data)
            self.assertFalse((root.parent / "outside").exists())


if __name__ == "__main__":
    unittest.main()
