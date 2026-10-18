"""Synthetic-only CPU contract checks; no real model or patient data."""
from __future__ import annotations

import builtins
import copy
import sys
import unittest
from unittest.mock import patch

import nibabel as nib
import numpy as np

from experiments import raidionics_nifti_cpu_runner as runner
from tests import test_raidionics_nifti_intent as fixtures


class MockCpuTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.NiftiIntentTests()
        self.case.setUp()
        self.addCleanup(self.case.tearDown)

    def command(self, stage, path):
        names = ("ARCHIVE_MD5", "ARCHIVE_BYTES", "ACQUISITION_RECEIPT_SHA256", "HEADER_MANIFEST_SHA256")
        setup = "\n".join(f"nifti.{n} = {getattr(runner.nifti, n)!r}" for n in names)
        code = ("import sys\nfrom experiments import raidionics_nifti_intent as nifti\n"
                + setup + "\nfrom experiments import raidionics_nifti_cpu_runner as runner\n"
                + "raise SystemExit(runner._worker(sys.argv[1]))\n")
        return [sys.executable, "-c", code, str(path)]

    def test_mock_roundtrip_without_ort_or_weight_staging(self):
        original_import = builtins.__import__

        def guarded(name, *args, **kwargs):
            if name.split(".")[0] == "onnxruntime":
                raise AssertionError("actual ORT import forbidden")
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=guarded), \
                patch.object(runner.control, "stage_model", side_effect=AssertionError("no weights")), \
                patch.object(runner.pinned, "create_real_session", side_effect=AssertionError("no real factory")):
            output = self.case.root / "candidate"
            result = runner.run_mock_candidate(self.case.intent, output, runtime=runner.MockCpuRuntime())
            verified = runner.verify_mock_candidate(self.case.intent, output, result)
        self.assertEqual(verified, result)
        self.assertEqual(result["runtime"]["real_forward_count"], 0)
        self.assertGreater(result["patch_count"], 0)

    def test_nonmock_and_subclass_rejected_before_source_read(self):
        class Override(runner.MockCpuRuntime):
            def run(self, *_args):
                raise AssertionError("never forward")

        for runtime in (Override(), runner.pinned.FakeSession(), object(),
                        runner.pinned.RealSessionHandle(object(), {})):
            with self.subTest(runtime=type(runtime).__name__), \
                    patch.object(runner.scientific, "_prepare", side_effect=AssertionError("never read")):
                with self.assertRaisesRegex(ValueError, "exact mock"):
                    runner.run_mock_candidate(self.case.intent, self.case.root / "bad", runtime=runtime)

    def test_prepare_geometry_tamper_rejected_before_forward(self):
        prepared = runner.scientific._prepare(self.case.intent)
        claim = runner._preparation(prepared)
        for key in claim:
            changed = copy.deepcopy(claim)
            changed[key] = None
            runtime = runner.MockCpuRuntime()
            with self.subTest(field=key), patch.object(runner.scientific, "_prepare", return_value=prepared):
                with self.assertRaisesRegex(ValueError, "before mock forward"):
                    runner.run_mock_candidate(self.case.intent, self.case.root / "bad", runtime=runtime,
                                              expected_prepare=changed)
            self.assertEqual(runtime.calls, [])

    def test_provider_and_metadata_reject(self):
        for method, value in (("get_providers", ["CUDAExecutionProvider"]), ("get_inputs", []),
                              ("get_outputs", [])):
            runtime = runner.MockCpuRuntime()
            with self.subTest(method=method), patch.object(runtime, method, return_value=value):
                with self.assertRaises(ValueError):
                    runner.run_mock_candidate(self.case.intent, self.case.root / "bad", runtime=runtime)
            self.assertEqual(runtime.calls, [])

    def test_receipt_and_candidate_tamper_reject(self):
        output = self.case.root / "candidate"
        result = runner.run_mock_candidate(self.case.intent, output, runtime=runner.MockCpuRuntime())
        for key in result:
            changed = copy.deepcopy(result)
            changed[key] = None
            with self.subTest(field=key), self.assertRaises((ValueError, TypeError, KeyError)):
                runner.verify_mock_candidate(self.case.intent, output, changed)
        path = output / "candidate.nii"
        raw = bytearray(path.read_bytes())
        raw[-1] ^= 1
        path.write_bytes(raw)
        with self.assertRaisesRegex(ValueError, "bytes changed"):
            runner.verify_mock_candidate(self.case.intent, output, result)

    def test_recomputed_hash_does_not_bypass_geometry_and_label_checks(self):
        for mutation in ("affine", "qform", "labels", "dtype"):
            with self.subTest(mutation=mutation):
                output = self.case.root / mutation
                result = runner.run_mock_candidate(self.case.intent, output, runtime=runner.MockCpuRuntime())
                path = output / "candidate.nii"
                original = nib.load(path)
                mask = np.array(original.dataobj.get_unscaled(), copy=True, order="C")
                affine = original.affine.copy()
                if mutation == "affine":
                    affine[0, 3] += 3
                elif mutation == "labels":
                    mask[0, 0, 0] = 2
                elif mutation == "dtype":
                    mask = mask.astype(np.uint16)
                changed = nib.Nifti1Image(mask, affine)
                changed.header.set_xyzt_units("mm")
                changed.header.set_slope_inter(1, 0)
                changed.set_qform(affine, code=0 if mutation == "qform" else 1)
                changed.set_sform(affine, code=1)
                nib.save(changed, path)
                result.update(candidate_bytes_sha256=runner.nifti._sha256_file(path)[0],
                              mask_sha256=runner._digest_array(mask), mask_nbytes=int(mask.nbytes),
                              affine_ras=affine.tolist())
                with self.assertRaisesRegex(ValueError, "source-grid|qform/sform|labels"):
                    runner.verify_mock_candidate(self.case.intent, output, result)

    def test_written_voxel_oracle_for_native_grids(self):
        values = np.zeros((12, 14, 10), dtype=np.float32)
        values[3:8, 4:10, 2:7] = np.arange(150, dtype=np.float32).reshape(5, 6, 5) + 300
        ijk = np.array((5, 6, 4))
        affines = (np.diag((1., 1., 1., 1.)), np.diag((-1., 1., 1., 1.)),
                   np.diag((2., 1., 3., 1.)), np.diag((-2., 1., 3., 1.)),
                   np.array(((0, -1, 0, 17), (2, 0, 0, -31), (0, 0, 3, 8), (0, 0, 0, 1)), float))
        functions, _ = runner.pinned.load_functions()
        for index, affine in enumerate(affines):
            with self.subTest(index=index):
                source = self.case.write(f"oracle{index}_t1c.nii.gz", values, affine)
                intent = self.case.capture(source)
                prepared = list(runner.scientific._prepare(intent))
                foreground, bbox, resampled = prepared[2:5]
                marker = np.linalg.inv(resampled.affine) @ foreground.affine @ np.r_[ijk - bbox[:3], 1]
                marker_ijk = np.rint(marker[:3]).astype(int)
                np.testing.assert_allclose(marker[:3], marker_ijk, atol=1e-7)
                probabilities = np.zeros(resampled.shape + (2,), np.float32)
                probabilities[..., 0] = 1
                probabilities[tuple(marker_ijk)] = (0, 1)
                injected = dict(functions)
                injected["__run_predictions_patch"] = lambda *_args, result=probabilities: result
                prepared[0] = injected
                output = self.case.root / f"oracle-{index}"
                with patch.object(runner.scientific, "_prepare", return_value=tuple(prepared)):
                    result = runner.run_mock_candidate(intent, output, runtime=runner.MockCpuRuntime())
                # Scientific writer is exercised; no patch forward is claimed by this oracle.
                expected = np.zeros(values.shape, np.uint8)
                expected[tuple(ijk)] = 1
                written = nib.load(output / "candidate.nii")
                np.testing.assert_array_equal(written.dataobj.get_unscaled(), expected)
                np.testing.assert_allclose(written.affine, affine, atol=1e-6)
                self.assertEqual(result["patch_count"], 0)

    def test_supervised_three_fresh_processes(self):
        artifact_root = self.case.root / "artifacts"
        artifact_root.mkdir()
        with patch.object(runner.control, "ARTIFACT_ROOT", artifact_root):
            result = runner.supervise_mock(intent=self.case.intent, run_dir=artifact_root / "accepted",
                python=sys.executable, sampler=lambda *_args: 1024, command_factory=self.command)
        self.assertEqual(result["status"], runner.SUCCESS, result)
        self.assertEqual([stage["stage"] for stage in result["stages"]], list(runner.STAGES))
        self.assertEqual(len({stage["pgid"] for stage in result["stages"]}), 3)
        for stage in result["stages"]:
            self.assertGreater(stage["post_go_rss_sample_count"], 0)
            self.assertTrue(stage["cleanup"]["process_group_absent"])
        for path in (artifact_root / "accepted").glob("*.json"):
            text = path.read_text()
            self.assertNotIn(str(self.case.image_path), text)
            self.assertNotIn("_gtv", text)

    def test_monitor_and_timeout_fail_closed(self):
        artifact_root = self.case.root / "artifacts"
        artifact_root.mkdir()
        with patch.object(runner.control, "ARTIFACT_ROOT", artifact_root):
            for name, sampler, timeout in (("monitor", lambda *_args: None, 20),
                                           ("rss", lambda *_args: 16 * 1024**3, 20),
                                           ("timeout", lambda *_args: 1, .001)):
                result = runner.supervise_mock(intent=self.case.intent, run_dir=artifact_root / name,
                    python=sys.executable, sampler=sampler, timeout=timeout, command_factory=self.command)
                self.assertFalse(result["overall_accepted"])
                self.assertTrue(result["stages"][0]["cleanup"]["process_group_absent"])

    def test_missing_post_go_sample_and_cleanup_failure_reject(self):
        artifact_root = self.case.root / "artifacts"
        artifact_root.mkdir()
        calls = 0

        def sampler(*_args):
            nonlocal calls
            calls += 1
            return 1024 if calls == 1 else None

        cleanup = runner.control.cleanup_group

        def failed_cleanup(process, **kwargs):
            cleanup(process, **kwargs)
            return {"process_group_absent": False, "leader_reaped": True}

        with patch.object(runner.control, "ARTIFACT_ROOT", artifact_root):
            missing = runner.supervise_mock(intent=self.case.intent, run_dir=artifact_root / "missing",
                python=sys.executable, sampler=sampler, command_factory=self.command)
            self.assertFalse(missing["overall_accepted"])
            self.assertTrue(missing["stages"][0]["go_sent"])
            self.assertEqual(missing["stages"][0]["post_go_rss_sample_count"], 0)
            with patch.object(runner.control, "cleanup_group", side_effect=failed_cleanup):
                failed = runner.supervise_mock(intent=self.case.intent, run_dir=artifact_root / "cleanup",
                    python=sys.executable, sampler=lambda *_args: 1024, command_factory=self.command)
            self.assertFalse(failed["overall_accepted"])

    def test_changed_source_geometry_rejected_before_forward(self):
        payload = self.case.intent.payload
        payload["geometry"]["affine_ras"][0][3] += 1
        changed = runner.nifti.NiftiSourceIntent(runner.nifti._json_bytes(payload))
        runtime = runner.MockCpuRuntime()
        with self.assertRaises(ValueError):
            runner.run_mock_candidate(changed, self.case.root / "bad-geometry", runtime=runtime)
        self.assertEqual(runtime.calls, [])

    def test_worker_identity_tamper(self):
        job = {"stage": "prepare", "nonce": "a" * 32, "intent_sha256": self.case.intent.sha256,
               "contract_sha256": runner._contract_sha256()}
        receipt = {"version": runner.VERSION, "stage": "prepare", "nonce": job["nonce"],
                   "worker_pid": 10, "worker_pgid": 10, "job_sha256": "b" * 64,
                   "intent_sha256": job["intent_sha256"], "contract_sha256": job["contract_sha256"],
                   "result": {"contract_sha256": job["contract_sha256"]}}
        runner._check_receipt(receipt, job, "b" * 64, 10)
        for key in receipt:
            changed = copy.deepcopy(receipt)
            changed[key] = None
            with self.subTest(key=key), self.assertRaises(ValueError):
                runner._check_receipt(changed, job, "b" * 64, 10)


if __name__ == "__main__":
    unittest.main()
