"""Synthetic-only subprocess acceptance checks for research NIfTI ingestion."""
from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from experiments import raidionics_nifti_worker_probe as probe
from tests import test_raidionics_nifti_intent as fixture_module

# The only pin override lives in this test-only process shim. The worker has no
# synthetic-pin options, and production calls retain the module's fixed pins.
SHIM = r'''
import sys, time
from pathlib import Path
from experiments import raidionics_nifti_intent as source
from experiments import raidionics_nifti_worker_probe as worker
source.ARCHIVE_MD5 = sys.argv[2]
source.ARCHIVE_BYTES = int(sys.argv[3])
source.ACQUISITION_RECEIPT_SHA256 = sys.argv[4]
source.HEADER_MANIFEST_SHA256 = sys.argv[5]
job = Path(sys.argv[1])
stage = job.name.split('-')[0]
read = source.read_verified_image
member = source._verify_archive_member
def marked_read(intent):
    (job.parent / (stage + '-pixel.marker')).touch()
    if sys.argv[6] == 'emit_path':
        print(intent.payload['source']['path'], flush=True)
        print(intent.payload['source']['path'], file=sys.stderr, flush=True)
    return read(intent)
def marked_member(*args, **kwargs):
    (job.parent / (stage + '-member.marker')).touch()
    return member(*args, **kwargs)
source.read_verified_image = marked_read
source._verify_archive_member = marked_member
if sys.argv[6] == 'forge_content' and stage == 'compute':
    original_summary = worker.image_summary
    def forged_summary(intent):
        summary = original_summary(intent)
        summary['content_sha256'] = '0' * 64
        return summary
    worker.image_summary = forged_summary
result = worker.worker(job)
if sys.argv[6] == 'late' and result == 0:
    time.sleep(2)
raise SystemExit(result)
'''


class NiftiWorkerTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture_module.NiftiIntentTests("test_source_intent_freezes_image_identity_and_verifies_actual_archive_member")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.temp = tempfile.TemporaryDirectory(dir="/private/tmp")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.artifact_root_patch = patch.object(probe.control, "ARTIFACT_ROOT", self.root)
        self.artifact_root_patch.start()
        self.addCleanup(self.artifact_root_patch.stop)
        self.counter = 0
        self.pins = [self.fixture.bundle["archive_path"]]
        from experiments import raidionics_nifti_intent as source

        self.pin_args = [source.ARCHIVE_MD5, str(source.ARCHIVE_BYTES), source.ACQUISITION_RECEIPT_SHA256,
                         source.HEADER_MANIFEST_SHA256]

    def command(self, stage, job_path, *, mode="normal"):
        return [sys.executable, "-c", SHIM, str(job_path), *self.pin_args, mode]

    def run_probe(self, *, sampler=None, command_factory=None, timeout=20., rss_limit=16 * 1024**3):
        self.counter += 1
        run_dir = self.root / f"run-{self.counter}"
        return probe.supervise(intent=self.fixture.intent, run_dir=run_dir, python=sys.executable,
                               timeout=timeout, rss_limit=rss_limit, interval=.01,
                               sampler=sampler or (lambda _pid, _timeout: 1024**2),
                               command_factory=command_factory or self.command), run_dir

    def assert_clean(self, result):
        for stage in result["stages"]:
            self.assertTrue(stage["cleanup"]["process_group_absent"])
            self.assertTrue(stage["cleanup"]["leader_reaped"])

    def test_two_real_children_read_and_independently_verify_array(self):
        seen_pre_go = []
        def sampler(pid, _timeout):
            directory = self.root / "run-1"
            for stage in ("compute", "verify"):
                ready = directory / f"{stage}-ready.json"
                if ready.exists() and not (directory / f"{stage}-started.json").exists():
                    seen_pre_go.append((stage, (directory / f"{stage}-pixel.marker").exists(),
                                        (directory / f"{stage}-member.marker").exists()))
            return 1024**2

        result, root = self.run_probe(sampler=sampler,
                                      command_factory=lambda stage, job: self.command(stage, job, mode="emit_path"))
        self.assertEqual(result["status"], probe.SUCCESS, result.get("error"))
        self.assertTrue(result["overall_accepted"])
        self.assertEqual(len(result["stages"]), 2)
        self.assertNotEqual(result["stages"][0]["pgid"], result["stages"][1]["pgid"])
        self.assertTrue(all(stage["go_sent"] for stage in result["stages"]))
        self.assertTrue(all(stage["post_go_rss_sample_count"] > 0 for stage in result["stages"]))
        self.assertTrue(seen_pre_go)
        self.assertTrue(all(not pixels and not member for _, pixels, member in seen_pre_go))
        self.assertTrue(all((root / f"{stage}-pixel.marker").exists() and (root / f"{stage}-member.marker").exists()
                            for stage in ("compute", "verify")))
        expected = hashlib.sha256(memoryview(self.fixture.image_path.read_bytes())).hexdigest()
        self.assertNotEqual(result["stages"][0]["receipt"]["image"]["content_sha256"], expected)
        self.assertEqual(result["stages"][0]["receipt"]["image"], result["stages"][1]["receipt"]["image"])
        self.assertEqual(result["stages"][0]["receipt"]["image"]["shape_ijk"], [12, 14, 10])
        for name in ("compute-job.json", "verify-job.json", "supervisor.json", "compute-result.json", "verify-result.json"):
            self.assertNotIn("synthetic_t1c", (root / name).read_text())
        self.assertEqual(stat.S_IMODE(root.stat().st_mode) & 0o077, 0)
        self.assertFalse(any(path.name.endswith(("-stdout.log", "-stderr.log")) for path in root.iterdir()))
        source_path = str(self.fixture.image_path)
        for path in root.iterdir():
            if path.is_file():
                self.assertNotIn(b"synthetic_t1c", path.read_bytes(), path.name)
                self.assertNotIn(source_path.encode(), path.read_bytes(), path.name)
        for stage in result["stages"]:
            receipt = stage["receipt"]
            self.assertEqual((receipt["model_session_count"], receipt["real_forward_count"]), (0, 0))
            self.assertNotIn("synthetic_t1c", json.dumps(receipt))
        self.assert_clean(result)

    def test_run_directory_must_be_fresh_under_approved_artifact_root(self):
        outside = self.root.parent / (self.root.name + "-outside") / "run"
        with self.assertRaises(ValueError):
            probe.supervise(intent=self.fixture.intent, run_dir=outside, python=sys.executable,
                            sampler=lambda *_: 1024)
        self.assertFalse(outside.exists())

    def test_verifier_reused_pid_is_rejected_before_go(self):
        stage_root = self.root / "pid-reuse"
        stage_root.mkdir(mode=0o700)
        reused_pid = os.getpid()
        job = {"protocol": probe.VERSION, "stage": "verify", "nonce": "a" * 32,
               "python": sys.executable, "intent_sha256": self.fixture.intent.sha256,
               "code_sha256": probe.code_hashes(), "thread_env": probe.THREAD_ENV,
               "producer_pid": reused_pid, "producer_job_sha256": "b" * 64,
               "producer_receipt_sha256": "c" * 64}
        job_path = stage_root / "verify-job.json"
        probe.control.write_json_new(job_path, job)

        class FakeProcess:
            returncode = None

            class RecordingStdin(io.StringIO):
                def close(self):
                    self.closed_text = self.getvalue()
                    super().close()

            def __init__(self, pid):
                self.pid = pid
                self.stdin = self.RecordingStdin()

        process = FakeProcess(reused_pid)
        start = time.monotonic()
        with (patch.object(probe.subprocess, "Popen", return_value=process),
              patch.object(probe.control, "cleanup_group", return_value={
                  "process_group_absent": True, "leader_reaped": True}),
              patch.object(probe.os, "getpgid", side_effect=AssertionError("PID guard must precede OS lookup"))):
            result = probe.supervised_stage(
                job, job_path, intent=self.fixture.intent, python=sys.executable,
                deadline=start + 5, start=start, rss_limit=16 * 1024**3, interval=.01,
                sampler=lambda *_: (_ for _ in ()).throw(AssertionError("must reject before sampling")),
                command_factory=lambda *_: [], prior_pgids=(reused_pid,))
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["go_sent"])
        self.assertEqual(result["post_go_rss_sample_count"], 0)
        self.assertEqual(process.stdin.closed_text, "")
        self.assertTrue(result["cleanup"]["process_group_absent"])

    def test_source_change_after_capture_is_rejected(self):
        self.fixture.image_path.write_bytes(self.fixture.image_path.read_bytes() + b"changed")
        result, root = self.run_probe()
        self.assertFalse(result["overall_accepted"])
        self.assertEqual(len(result["stages"]), 1)
        self.assertTrue((root / "compute-started.json").exists())
        self.assert_clean(result)

    def test_monitor_fails_closed_before_go_and_after_go(self):
        def before(_pid, _timeout):
            raise RuntimeError("monitor unavailable")
        result, root = self.run_probe(sampler=before)
        self.assertFalse(result["overall_accepted"])
        self.assertFalse(result["stages"][0]["go_sent"])
        self.assertFalse((root / "compute-pixel.marker").exists())
        self.assertFalse((root / "compute-member.marker").exists())
        self.assert_clean(result)

        def after(_pid, _timeout):
            if (self.root / "run-2" / "compute-pixel.marker").exists():
                raise RuntimeError("monitor unavailable")
            return 1024**2
        result, _ = self.run_probe(sampler=after, command_factory=lambda stage, job: self.command(stage, job, mode="late"))
        self.assertFalse(result["overall_accepted"])
        self.assertTrue(result["stages"][0]["go_sent"])
        self.assertTrue((self.root / "run-2" / "compute-pixel.marker").exists())
        self.assert_clean(result)

    def test_rss_timeout_cancel_and_late_receipt_are_rejected(self):
        result, root = self.run_probe(sampler=lambda _pid, _timeout: 1024**2, rss_limit=1024**2)
        self.assertEqual(result["status"], "resource_limited")
        self.assertFalse(result["stages"][0]["go_sent"])
        self.assertFalse((root / "compute-pixel.marker").exists())
        self.assert_clean(result)

        def timeout(_pid, _timeout):
            if (self.root / "run-2" / "compute-pixel.marker").exists():
                time.sleep(.6)
            return 1024**2
        result, root = self.run_probe(sampler=timeout, timeout=.5,
                                      command_factory=lambda stage, job: self.command(stage, job, mode="late"))
        self.assertEqual(result["status"], "time_out")
        self.assertTrue(result["stages"][0]["go_sent"])
        self.assertTrue((root / "compute-pixel.marker").exists())
        self.assert_clean(result)

        def cancel(_pid, _timeout):
            if (self.root / "run-3" / "compute-pixel.marker").exists():
                raise KeyboardInterrupt
            return 1024**2
        result, root = self.run_probe(sampler=cancel,
                                      command_factory=lambda stage, job: self.command(stage, job, mode="late"))
        self.assertEqual(result["status"], "cancelled")
        self.assertTrue(result["stages"][0]["go_sent"])
        self.assertTrue((root / "compute-pixel.marker").exists())
        self.assert_clean(result)

        result, root = self.run_probe(command_factory=lambda stage, job: self.command(stage, job, mode="late"), timeout=.5)
        self.assertEqual(result["status"], "time_out")
        self.assertTrue((root / "compute-result.json").exists())
        self.assertFalse(result["overall_accepted"])
        self.assert_clean(result)

        def high_after(_pid, _timeout):
            return 1024**2 if not (self.root / "run-5" / "compute-pixel.marker").exists() else 2 * 1024**2
        result, root = self.run_probe(sampler=high_after, rss_limit=2 * 1024**2,
                                      command_factory=lambda stage, job: self.command(stage, job, mode="late"))
        self.assertEqual(result["status"], "resource_limited")
        self.assertTrue(result["stages"][0]["go_sent"])
        self.assertTrue((root / "compute-pixel.marker").exists())
        self.assert_clean(result)

    def test_job_nonce_pid_hash_and_receipt_tampering_rejected(self):
        result, root = self.run_probe()
        self.assertTrue(result["overall_accepted"])
        compute_job = json.loads((root / "compute-job.json").read_text())
        verify_job = json.loads((root / "verify-job.json").read_text())
        compute = result["stages"][0]["receipt"]
        verify = result["stages"][1]["receipt"]
        for key, bad in (("nonce", "0" * 32), ("worker_pid", 1), ("worker_pgid", 1),
                         ("job_sha256", "0" * 64), ("intent_sha256", "0" * 64),
                         ("model_session_count", 1)):
            forged = dict(compute, **{key: bad})
            with self.subTest(key=key), self.assertRaises(ValueError):
                probe.check_receipt(forged, compute_job, result["stages"][0]["pgid"], probe.file_sha(root / "compute-job.json"), self.fixture.intent)
        for key, bad in (("geometry_sha256", "0" * 64),
                         ("shape_ijk", [1, 2, 3]), ("dtype", "<f8"), ("nbytes", 1)):
            forged = dict(compute, image=dict(compute["image"], **{key: bad}))
            with self.subTest(key=key), self.assertRaises(ValueError):
                probe.check_receipt(forged, compute_job, result["stages"][0]["pgid"], probe.file_sha(root / "compute-job.json"), self.fixture.intent)
        forged = dict(verify, producer_receipt_sha256="0" * 64)
        with self.assertRaises(ValueError):
            probe.check_receipt(forged, verify_job, result["stages"][1]["pgid"], probe.file_sha(root / "verify-job.json"), self.fixture.intent)
        self.assert_clean(result)

    def test_content_hash_tamper_is_rejected_by_second_child(self):
        def forged(stage, job):
            return self.command(stage, job, mode="forge_content" if stage == "compute" else "normal")
        result, _ = self.run_probe(command_factory=forged)
        self.assertFalse(result["overall_accepted"])
        self.assertEqual(len(result["stages"]), 2)
        self.assertEqual(result["stages"][0]["status"], "stage_accepted")
        self.assertTrue(result["stages"][1]["go_sent"])
        self.assert_clean(result)

    def test_changed_intent_between_stages_is_rejected(self):
        def changed(stage, job):
            if stage == "verify":
                payload = json.loads(job.read_text())
                payload["intent_sha256"] = "0" * 64
                job.write_text(json.dumps(payload))
            return self.command(stage, job)
        result, _ = self.run_probe(command_factory=changed)
        self.assertFalse(result["overall_accepted"])
        self.assertEqual(len(result["stages"]), 2)
        self.assert_clean(result)


if __name__ == "__main__":
    unittest.main()
