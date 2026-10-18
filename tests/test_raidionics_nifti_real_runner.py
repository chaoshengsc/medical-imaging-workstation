"""Three-worker CPU capability contract with synthetic NIfTI/ZIP and mock ORT."""
from __future__ import annotations

import copy
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import nibabel as nib
import numpy as np

from experiments import raidionics_nifti_real_runner as real
from tests import test_raidionics_nifti_cpu_adapter as adapter_fixtures
from tests import test_raidionics_nifti_intent as fixtures


def worker_test_hook(synthetic_zip, *, stall_after_stage=False):
    """Python-only hook: job JSON cannot select this function or an asset path."""
    def hook():
        def stage(fixed_zip, directory):
            if fixed_zip != real.control.FIXED_ZIP:
                raise AssertionError("fixed ZIP argument changed")
            with zipfile.ZipFile(synthetic_zip) as archive:
                content = archive.read(real.control.MODEL_MEMBER)
            path = directory / "model.onnx"
            path.write_bytes(content)
            if stall_after_stage:
                time.sleep(60)
            return path
        return adapter_fixtures.MockOrt(), stage
    return hook


def worker_test_main(job_path, synthetic_zip, stall_after_stage=False):
    original_open = Path.open
    original_import_module = real.adapter.importlib.import_module

    def guarded_open(path, *args, **kwargs):
        if path == real.control.FIXED_ZIP:
            raise AssertionError("real fixed ZIP read forbidden")
        return original_open(path, *args, **kwargs)

    def guarded_import(name, *args, **kwargs):
        if name == "onnxruntime":
            raise AssertionError("real ORT import forbidden")
        return original_import_module(name, *args, **kwargs)

    with patch.object(real.control, "stage_model", side_effect=AssertionError("real stage forbidden")), \
            patch.object(real.adapter.importlib, "import_module", side_effect=guarded_import), \
            patch.object(Path, "open", guarded_open):
        return real._worker(job_path, test_hook=worker_test_hook(
            Path(synthetic_zip), stall_after_stage=stall_after_stage))


class NiftiRealRunnerTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.NiftiIntentTests()
        self.case.setUp()
        self.addCleanup(self.case.tearDown)
        self.root = Path(tempfile.mkdtemp(dir="/private/tmp"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root))
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir()
        self.synthetic_zip = self.root / "synthetic-model.zip"
        with zipfile.ZipFile(self.synthetic_zip, "w") as archive:
            archive.writestr(real.control.MODEL_MEMBER, b"synthetic ONNX placeholder")

    def command(self, _stage, job_path):
        pins = ("ARCHIVE_MD5", "ARCHIVE_BYTES", "ACQUISITION_RECEIPT_SHA256", "HEADER_MANIFEST_SHA256")
        setup = "\n".join(f"nifti.{name} = {getattr(real.nifti, name)!r}" for name in pins)
        code = ("import sys\nfrom experiments import raidionics_nifti_intent as nifti\n"
                + setup + "\nfrom tests.test_raidionics_nifti_real_runner import worker_test_main\n"
                + "raise SystemExit(worker_test_main(sys.argv[1], sys.argv[2], len(sys.argv) > 3 and sys.argv[3] == 'stall'))\n")
        return [sys.executable, "-c", code, str(job_path), str(self.synthetic_zip)]

    def supervise_test(self, name, **kwargs):
        with patch.object(real.control, "ARTIFACT_ROOT", self.artifacts):
            return real._supervise_contract_test(intent=self.case.intent,
                run_dir=self.artifacts / name, python=sys.executable,
                command_factory=self.command, sampler=lambda *_args: 1024, **kwargs)

    def go_marker(self):
        marker = (self.case.intent.sha256, "compute", real.TEST_MODE,
                  "a" * 32, real._GO_QUALIFIED)
        return patch.object(real, "_ACTIVE_WORKER_GO", marker)

    def test_three_fresh_processes_and_test_counts(self):
        result = self.supervise_test("accepted")
        self.assertEqual(result["status"], real.TEST_SUCCESS, result)
        self.assertTrue(result["overall_accepted"])
        self.assertEqual(len({item["pgid"] for item in result["stages"]}), 3)
        self.assertTrue(all(item["post_go_rss_sample_count"] > 0 for item in result["stages"]))
        self.assertTrue(all(item["cleanup"]["process_group_absent"] for item in result["stages"]))
        receipt = result["stages"][-1]["receipt"]["result"]
        runtime = receipt["runtime"]
        self.assertEqual(runtime["kind"], real.TEST_MODE)
        self.assertTrue(runtime["test_injected"])
        self.assertEqual((runtime["real_session_count"], runtime["real_forward_count"]), (0, 0))
        self.assertEqual(runtime["simulated_session_count"], 1)
        self.assertEqual(runtime["simulated_patch_count"], receipt["patch_count"])
        self.assertGreater(receipt["patch_count"], 0)
        self.assertNotEqual(receipt["staged_model_sha256"], real.pinned.ASSET["onnx_sha256"])
        self.assertFalse((self.artifacts / "accepted" / "staged-model").exists())
        self.assertEqual(result["stages"][1]["staging_cleanup"]["status"], "absent")
        self.assertIn("experiments/raidionics_nifti_cpu_adapter.py", real._code_hashes())
        for path in (self.artifacts / "accepted").glob("*.json"):
            text = path.read_text()
            self.assertNotIn(str(self.case.image_path), text)
            self.assertNotIn("_gtv", text)

    def test_no_go_and_wrong_intent_reject_before_staging(self):
        root = self.artifacts / "manual"
        root.mkdir()
        job = {"version": real.VERSION, "stage": "prepare", "nonce": "a" * 32,
               "python": sys.executable, "intent_sha256": self.case.intent.sha256,
               "code_sha256": real._code_hashes(),
               "contract_sha256": real._contract_sha256(real.TEST_MODE),
               "runtime": real.TEST_MODE, "previous": None, "prior_pid": None}
        path = root / "prepare-job.json"
        real.common._write_json(path, job)
        env = dict(os.environ, **real.pinned.THREAD_ENV, PYTHONDONTWRITEBYTECODE="1")
        process = subprocess.Popen(self.command("prepare", path), stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True,
            env=env, start_new_session=True)
        try:
            process.communicate("BAD\n", timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        self.assertEqual(process.returncode, 2)
        self.assertFalse((root / "prepare-result.json").exists())
        self.assertFalse((root / "staged-model").exists())

        job["intent_sha256"] = "0" * 64
        path.unlink()
        (root / "prepare-ready.json").unlink()
        (root / "prepare-failure.json").unlink()
        real.common._write_json(path, job)
        with patch.object(sys, "stdin", io.StringIO(f"GO {job['nonce']}\n{self.case.intent.canonical_json.decode()}\n")), \
                patch.dict(os.environ, real.pinned.THREAD_ENV):
            self.assertEqual(real._worker(path, test_hook=worker_test_hook(self.synthetic_zip)), 2)
        self.assertFalse((root / "staged-model").exists())

    def test_wrong_prepare_rejects_before_staging_and_clears_context(self):
        prepared = real.scientific._prepare(self.case.intent)
        wrong = real.scientific._prepare_claim(prepared)
        wrong["normalized_sha256"] = "0" * 64
        with self.go_marker(), patch.object(real.scientific, "_prepare", return_value=prepared), \
                patch.object(real.adapter, "create_nifti_cpu_session", side_effect=AssertionError("stage")):
            with self.assertRaisesRegex(ValueError, "before staging"):
                real._run_candidate(self.case.intent, self.root / "wrong", wrong,
                                    self.root / "wrong-model", test_hook=worker_test_hook(self.synthetic_zip))
        self.assertIsNone(real.adapter._ACTIVE_COMPUTE_CONTEXT)
        self.assertFalse((self.root / "wrong-model").exists())

    def test_production_helper_without_worker_go_rejects_before_source(self):
        with patch.object(real, "_ACTIVE_WORKER_GO", None), \
                patch.object(real.scientific, "_prepare", side_effect=AssertionError("source read")), \
                patch.object(real.control, "stage_model", side_effect=AssertionError("asset stage")), \
                patch.object(real.adapter.importlib, "import_module", side_effect=AssertionError("ORT import")):
            with self.assertRaisesRegex(ValueError, "monitored compute GO"):
                real._run_candidate(self.case.intent, self.root / "no-go-candidate", {},
                                    self.root / "no-go-model")
            with self.assertRaisesRegex(ValueError, "monitored compute GO"):
                real._run_candidate(self.case.intent, self.root / "no-go-test-candidate", {},
                                    self.root / "no-go-test-model",
                                    test_hook=worker_test_hook(self.synthetic_zip))
        self.assertFalse((self.root / "no-go-model").exists())
        self.assertFalse((self.root / "no-go-test-model").exists())

    def test_alternate_python_path_rejected_before_dispatch(self):
        alias = self.root / "python-alias"
        alias.symlink_to(Path(sys.executable))
        run_dir = self.artifacts / "wrong-python"
        with self.assertRaisesRegex(ValueError, "current Python executable"):
            real.supervise_real(intent=self.case.intent, run_dir=run_dir, python=str(alias))
        self.assertFalse(run_dir.exists())

    def test_rejected_existing_and_symlink_staging_preserve_existing_files(self):
        prepared = real.scientific._prepare(self.case.intent)
        claim = real.scientific._prepare_claim(prepared)
        existing = self.root / "existing-model"
        existing.mkdir()
        original = existing / "model.onnx"
        original.write_bytes(b"pre-existing content")
        with self.go_marker(), patch.object(real.scientific, "_prepare", return_value=prepared):
            with self.assertRaisesRegex(ValueError, "fresh model staging directory"):
                real._run_candidate(self.case.intent, self.root / "candidate-existing", claim,
                                    existing, test_hook=worker_test_hook(self.synthetic_zip))
        self.assertEqual(original.read_bytes(), b"pre-existing content")

        parent = self.root / "actual-parent"
        parent.mkdir()
        keep = parent / "keep.bin"
        keep.write_bytes(b"keep")
        linked = self.root / "linked-parent"
        linked.symlink_to(parent, target_is_directory=True)
        with self.go_marker(), patch.object(real.scientific, "_prepare", return_value=prepared):
            with self.assertRaisesRegex(ValueError, "nonsymlink"):
                real._run_candidate(self.case.intent, self.root / "candidate-linked", claim,
                                    linked / "new-model", test_hook=worker_test_hook(self.synthetic_zip))
        self.assertEqual(keep.read_bytes(), b"keep")
        self.assertFalse((parent / "new-model").exists())
        self.assertIsNone(real.adapter._ACTIVE_COMPUTE_CONTEXT)

    def test_partial_staging_failure_cleans_only_factory_owned_file(self):
        prepared = real.scientific._prepare(self.case.intent)
        claim = real.scientific._prepare_claim(prepared)
        keep = self.root / "neighbor.bin"
        keep.write_bytes(b"keep")

        def broken_hook():
            def stage(_zip_path, directory):
                (directory / "model.onnx").write_bytes(b"partial")
                raise ValueError("synthetic staging failure")
            return adapter_fixtures.MockOrt(), stage

        with self.go_marker(), patch.object(real.scientific, "_prepare", return_value=prepared):
            with self.assertRaisesRegex(ValueError, "synthetic staging failure"):
                real._run_candidate(self.case.intent, self.root / "candidate-partial", claim,
                                    self.root / "owned-partial", test_hook=broken_hook)
        self.assertFalse((self.root / "owned-partial").exists())
        self.assertEqual(keep.read_bytes(), b"keep")
        self.assertIsNone(real.adapter._ACTIVE_COMPUTE_CONTEXT)

    def test_real_and_injected_counts_cannot_be_confused(self):
        result = self.supervise_test("counts")
        self.assertTrue(result["overall_accepted"], result)
        receipt = result["stages"][-1]["receipt"]["result"]
        for change in (lambda value: value["runtime"].update(kind=real.REAL_MODE),
                       lambda value: value["runtime"].update(real_session_count=1),
                       lambda value: value["runtime"].update(real_forward_count=value["patch_count"]),
                       lambda value: value["runtime"].update(test_injected=False)):
            changed = copy.deepcopy(receipt)
            change(changed)
            with self.assertRaises(ValueError):
                real._check_candidate_result(changed, real.TEST_MODE)
        self.assertNotEqual(real._contract_sha256(real.REAL_MODE), real._contract_sha256(real.TEST_MODE))
        root = self.artifacts / "test-hook-on-real"
        root.mkdir()
        job = {"version": real.VERSION, "stage": "prepare", "nonce": "b" * 32,
               "python": sys.executable, "intent_sha256": self.case.intent.sha256,
               "code_sha256": real._code_hashes(),
               "contract_sha256": real._contract_sha256(real.REAL_MODE),
               "runtime": real.REAL_MODE, "previous": None, "prior_pid": None}
        path = root / "prepare-job.json"
        real.common._write_json(path, job)
        self.assertEqual(real._worker(path, test_hook=worker_test_hook(self.synthetic_zip)), 2)
        self.assertFalse((root / "prepare-ready.json").exists())

    def test_runtime_hash_affine_and_labels_reject(self):
        result = self.supervise_test("tamper")
        self.assertTrue(result["overall_accepted"], result)
        receipt = result["stages"][-1]["receipt"]["result"]
        output = self.artifacts / "tamper" / "candidate"
        preparation = result["stages"][0]["receipt"]["result"]
        changed = copy.deepcopy(receipt)
        changed["runtime"]["observed"]["providers"] = ["CUDAExecutionProvider"]
        with self.assertRaisesRegex(ValueError, "observation"):
            real._verify_candidate(self.case.intent, output, changed, preparation)
        changed = copy.deepcopy(receipt)
        changed["candidate_bytes_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "bytes changed"):
            real._verify_candidate(self.case.intent, output, changed, preparation)
        changed = copy.deepcopy(receipt)
        changed["staged_model_sha256"] = real.pinned.ASSET["onnx_sha256"]
        with self.assertRaisesRegex(ValueError, "candidate receipt"):
            real._verify_candidate(self.case.intent, output, changed, preparation)
        for kind in ("affine", "labels"):
            path = output / "candidate.nii"
            original_bytes = path.read_bytes()
            original = nib.load(path)
            mask = np.array(original.dataobj.get_unscaled(), copy=True, order="C")
            affine = original.affine.copy()
            if kind == "affine":
                affine[0, 3] += 3
            else:
                mask[0, 0, 0] = 2
            changed_image = nib.Nifti1Image(mask, affine)
            changed_image.header.set_xyzt_units("mm")
            changed_image.header.set_slope_inter(1, 0)
            changed_image.set_qform(affine, code=1)
            changed_image.set_sform(affine, code=1)
            nib.save(changed_image, path)
            changed = copy.deepcopy(receipt)
            changed.update(candidate_bytes_sha256=real.nifti._sha256_file(path)[0],
                           mask_sha256=real.common._digest_array(mask),
                           affine_ras=affine.tolist())
            with self.assertRaisesRegex(ValueError, "source-grid|corners|labels"):
                real._verify_candidate(self.case.intent, output, changed, preparation)
            path.write_bytes(original_bytes)

    def test_monitor_timeout_and_cleanup_fail_closed(self):
        with patch.object(real.control, "ARTIFACT_ROOT", self.artifacts):
            for name, sampler, timeout in (("monitor", lambda *_args: None, 20),
                                           ("rss", lambda *_args: 16 * 1024**3, 20),
                                           ("timeout", lambda *_args: 1, .001)):
                result = real._supervise_contract_test(intent=self.case.intent,
                    run_dir=self.artifacts / name, python=sys.executable,
                    command_factory=self.command, sampler=sampler, timeout=timeout)
                self.assertFalse(result["overall_accepted"])
                self.assertTrue(result["stages"][0]["cleanup"]["process_group_absent"])

            cleanup = real.control.cleanup_group

            def failed_cleanup(process, **kwargs):
                cleanup(process, **kwargs)
                return {"process_group_absent": False, "leader_reaped": True}

            with patch.object(real.control, "cleanup_group", side_effect=failed_cleanup):
                result = real._supervise_contract_test(intent=self.case.intent,
                    run_dir=self.artifacts / "cleanup", python=sys.executable,
                    command_factory=self.command, sampler=lambda *_args: 1024)
            self.assertFalse(result["overall_accepted"])

    def test_parent_removes_owned_model_copy_after_worker_termination(self):
        run_dir = self.artifacts / "killed-after-stage"
        staged_model = run_dir / "staged-model" / "model.onnx"
        original_zip = self.synthetic_zip.read_bytes()

        def command(stage, job_path):
            result = self.command(stage, job_path)
            if stage == "compute":
                result.append("stall")
            return result

        def sampler(_pid, _timeout):
            return 16 * 1024**3 if staged_model.exists() else 1024

        with patch.object(real.control, "ARTIFACT_ROOT", self.artifacts):
            result = real._supervise_contract_test(intent=self.case.intent,
                run_dir=run_dir, python=sys.executable, command_factory=command,
                sampler=sampler, timeout=20, interval=.01)
        self.assertFalse(result["overall_accepted"])
        self.assertEqual([stage["stage"] for stage in result["stages"]],
                         ["prepare", "compute"])
        compute = result["stages"][1]
        self.assertEqual(compute["status"], "resource_limited", result)
        self.assertTrue(compute["go_sent"])
        self.assertTrue(compute["cleanup"]["process_group_absent"])
        self.assertTrue(compute["cleanup"]["leader_reaped"])
        self.assertEqual(compute["staging_cleanup"]["status"], "removed_model_copy")
        self.assertFalse(staged_model.parent.exists())
        self.assertEqual(self.synthetic_zip.read_bytes(), original_zip)

    def test_parent_cleanup_rejects_unknown_file_and_symlink(self):
        run_dir = self.artifacts / "unexpected-staging"
        staged = run_dir / "staged-model"
        staged.mkdir(parents=True)
        model = staged / "model.onnx"
        model.write_bytes(b"synthetic model copy")
        unknown = staged / "unrelated.bin"
        unknown.write_bytes(b"keep unrelated")
        with self.assertRaisesRegex(ValueError, "unfamiliar staging contents"):
            real._cleanup_staged_copy(run_dir)
        self.assertEqual(model.read_bytes(), b"synthetic model copy")
        self.assertEqual(unknown.read_bytes(), b"keep unrelated")

        model.unlink()
        unknown.unlink()
        outside = self.root / "outside-model.onnx"
        outside.write_bytes(b"keep outside")
        model.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "nonsymlink"):
            real._cleanup_staged_copy(run_dir)
        self.assertTrue(model.is_symlink())
        self.assertEqual(outside.read_bytes(), b"keep outside")

    def test_preexisting_run_dir_rejects_before_dispatch_without_cleanup(self):
        run_dir = self.artifacts / "preexisting-run"
        staged = run_dir / "staged-model"
        staged.mkdir(parents=True)
        model = staged / "model.onnx"
        model.write_bytes(b"preexisting model")
        unknown = staged / "unrelated.bin"
        unknown.write_bytes(b"preexisting unrelated")
        with patch.object(real.control, "ARTIFACT_ROOT", self.artifacts), \
                patch.object(real.common.subprocess, "Popen", side_effect=AssertionError("dispatched")):
            with self.assertRaises((FileExistsError, ValueError)):
                real._supervise_contract_test(intent=self.case.intent, run_dir=run_dir,
                    python=sys.executable, command_factory=self.command, sampler=lambda *_args: 1024)
        self.assertEqual(model.read_bytes(), b"preexisting model")
        self.assertEqual(unknown.read_bytes(), b"preexisting unrelated")


if __name__ == "__main__":
    unittest.main()
