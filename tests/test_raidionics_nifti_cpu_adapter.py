"""Synthetic NIfTI and mock ORT only; real asset and ORT access are spies."""
from __future__ import annotations

import copy
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import nibabel as nib
import numpy as np

from experiments import raidionics_case_runner as pinned
from experiments import raidionics_nifti_cpu_adapter as adapter
from tests import test_raidionics_nifti_intent as fixtures


class MockOrtSession(pinned.FakeSession):
    def __init__(self, options, failure=None):
        super().__init__()
        self.options = options
        self.failure = failure
        self._enable_fallback = True

    def disable_fallback(self):
        if self.failure != "fallback":
            self._enable_fallback = False

    def get_session_options(self):
        if self.failure == "options":
            return SimpleNamespace(intra_op_num_threads=2, inter_op_num_threads=1,
                                   execution_mode="ORT_SEQUENTIAL")
        if self.failure == "inter_threads":
            return SimpleNamespace(intra_op_num_threads=1, inter_op_num_threads=2,
                                   execution_mode="ORT_SEQUENTIAL")
        if self.failure == "execution_mode":
            return SimpleNamespace(intra_op_num_threads=1, inter_op_num_threads=1,
                                   execution_mode="ORT_PARALLEL")
        return self.options

    def get_providers(self):
        return ["CUDAExecutionProvider"] if self.failure == "session_provider" else super().get_providers()

    def get_inputs(self):
        return [] if self.failure == "metadata" else super().get_inputs()

    def get_outputs(self):
        return [] if self.failure == "output_metadata" else super().get_outputs()


class MockOrt:
    __version__ = adapter.control.ORT_VERSION
    ExecutionMode = SimpleNamespace(ORT_SEQUENTIAL="ORT_SEQUENTIAL")

    def __init__(self, failure=None):
        self.failure = failure
        self.sessions = []

    def get_available_providers(self):
        return ["CUDAExecutionProvider"] if self.failure == "availability" else ["CPUExecutionProvider"]

    def SessionOptions(self):
        return SimpleNamespace(intra_op_num_threads=0, inter_op_num_threads=0, execution_mode=None)

    def InferenceSession(self, model, *, sess_options, providers):
        if Path(model).name != "model.onnx" or providers != ["CPUExecutionProvider"]:
            raise AssertionError("fixed mock session call changed")
        session = MockOrtSession(sess_options, self.failure)
        self.sessions.append(session)
        return session


class NiftiCpuAdapterTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.NiftiIntentTests()
        self.case.setUp()
        self.addCleanup(self.case.tearDown)
        self.intent = self.case.intent
        # A synthetic prepared result keeps this contract test independent of
        # the locally cached pinned backend source used by load_functions().
        image = nib.Nifti1Image(np.arange(3 * 4 * 5, dtype=np.float32).reshape(3, 4, 5), np.eye(4))
        foreground = nib.Nifti1Image(np.ones((2, 3, 4), dtype=np.float32), np.eye(4))
        resampled = nib.Nifti1Image(np.ones((2, 3, 4), dtype=np.float32), np.eye(4))
        normalized = np.ascontiguousarray(np.arange(24, dtype=np.float32).reshape(2, 3, 4) / 24)
        self.prepared = (None, image, foreground, (1, 3, 1, 4, 1, 5), resampled,
                         normalized, {"intent_sha256": self.intent.sha256}, "pinned-source-synthetic")
        prepare_patcher = patch.object(adapter.scientific, "_prepare", return_value=self.prepared)
        self.prepare_spy = prepare_patcher.start()
        self.addCleanup(prepare_patcher.stop)
        self.claim = adapter.scientific._prepare_claim(self.prepared)
        self.context = adapter.NiftiComputeContext(
            self.intent.sha256, adapter.scientific._json_digest(self.claim),
            adapter._COMPUTE_QUALIFIED)
        self.root = Path(tempfile.mkdtemp(dir="/private/tmp"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root))
        self.zip_path = self.root / "synthetic-model.zip"
        with zipfile.ZipFile(self.zip_path, "w") as archive:
            archive.writestr(adapter.control.MODEL_MEMBER, b"synthetic ONNX placeholder")
        self.stage_calls = []

    def stage(self, zip_path, directory):
        self.assertEqual(zip_path, adapter.control.FIXED_ZIP)
        self.stage_calls.append(zip_path)
        with zipfile.ZipFile(self.zip_path) as archive:
            data = archive.read(adapter.control.MODEL_MEMBER)
        model = directory / "model.onnx"
        model.write_bytes(data)
        return model

    def create(self, name="model", *, intent=None, claim=None, context=None, ort=None):
        return adapter.create_nifti_cpu_session(
            self.intent if intent is None else intent,
            self.claim if claim is None else claim,
            self.context if context is None else context,
            self.root / name, ort_module=MockOrt() if ort is None else ort,
            stage_model=self.stage)

    def test_good_mock_factory_is_explicitly_test_injected(self):
        with patch.object(adapter, "_ACTIVE_COMPUTE_CONTEXT", self.context), \
                patch.object(adapter.control, "stage_model", side_effect=AssertionError("real asset read")), \
                patch.object(adapter.importlib, "import_module", side_effect=AssertionError("real ORT import")):
            handle = self.create()
        self.assertTrue(handle.test_injected)
        self.assertTrue(handle.runtime["test_injected_ort"])
        self.assertEqual(handle.intent_sha256, self.intent.sha256)
        self.assertEqual(handle.prepare_sha256, adapter.scientific._json_digest(self.claim))
        self.assertEqual(handle.observed_runtime["providers"], ["CPUExecutionProvider"])
        self.assertEqual(handle.observed_runtime["inputs"][0]["name"], "input")
        self.assertEqual(len(handle.observed_runtime["outputs"]), 4)
        self.assertEqual(len(self.stage_calls), 1)
        self.assertEqual(handle.session.calls, [])
        with self.assertRaisesRegex(ValueError, "production NIfTI"):
            adapter.production_facade(handle, self.intent, self.claim)

    def test_context_and_intent_fail_before_source_asset_or_ort(self):
        wrong_context = adapter.NiftiComputeContext("0" * 64, self.context.prepare_sha256,
                                                    adapter._COMPUTE_QUALIFIED)
        wrong_payload = self.intent.payload
        wrong_payload["source"]["sha256"] = "0" * 64
        wrong_intent = adapter.nifti.NiftiSourceIntent(adapter.nifti._json_bytes(wrong_payload))
        for intent, context, active in (
                (self.intent, self.context, None),
                (self.intent, wrong_context, wrong_context),
                (self.intent, self.context, wrong_context),
                (wrong_intent, self.context, self.context),
                (object(), self.context, self.context)):
            with self.subTest(intent=type(intent).__name__, active=active is not None), \
                    patch.object(adapter, "_ACTIVE_COMPUTE_CONTEXT", active), \
                    patch.object(adapter.scientific, "_prepare", side_effect=AssertionError("source read")), \
                    patch.object(adapter.control, "stage_model", side_effect=AssertionError("asset read")), \
                    patch.object(adapter.importlib, "import_module", side_effect=AssertionError("ORT import")):
                with self.assertRaises(ValueError):
                    self.create(intent=intent, context=context)
        self.assertEqual(self.stage_calls, [])

    def test_production_path_without_context_never_stages_or_imports(self):
        with patch.object(adapter.scientific, "_prepare", side_effect=AssertionError("source read")), \
                patch.object(adapter.control, "stage_model", side_effect=AssertionError("fixed asset read")), \
                patch.object(adapter.importlib, "import_module", side_effect=AssertionError("ORT import")):
            with self.assertRaisesRegex(ValueError, "context"):
                adapter.create_nifti_cpu_session(self.intent, self.claim, self.context,
                                                 self.root / "production")

    def test_prepare_claim_must_match_context_then_fresh_source(self):
        changed = copy.deepcopy(self.claim)
        changed["resampled_affine_ras"][0][3] += 1
        with patch.object(adapter, "_ACTIVE_COMPUTE_CONTEXT", self.context), \
                patch.object(adapter.scientific, "_prepare", side_effect=AssertionError("source read")):
            with self.assertRaisesRegex(ValueError, "context"):
                self.create(claim=changed)
        for key in self.claim:
            changed = copy.deepcopy(self.claim)
            changed[key] = None
            context = adapter.NiftiComputeContext(
                self.intent.sha256, adapter.scientific._json_digest(changed),
                adapter._COMPUTE_QUALIFIED)
            with self.subTest(field=key), patch.object(adapter, "_ACTIVE_COMPUTE_CONTEXT", context), \
                    patch.object(adapter.control, "stage_model", side_effect=AssertionError("asset read")), \
                    patch.object(adapter.importlib, "import_module", side_effect=AssertionError("ORT import")):
                with self.assertRaisesRegex(ValueError, "fresh NIfTI prepare"):
                    self.create(name=f"bad-{key}", claim=changed, context=context)
        self.assertEqual(self.stage_calls, [])

    def test_version_provider_options_metadata_and_fallback_fail(self):
        for failure in ("version", "availability", "session_provider", "options",
                        "inter_threads", "execution_mode", "metadata", "output_metadata", "fallback"):
            ort = MockOrt(failure)
            if failure == "version":
                ort.__version__ = "0.0"
            with self.subTest(failure=failure), patch.object(adapter, "_ACTIVE_COMPUTE_CONTEXT", self.context), \
                    patch.object(adapter.control, "stage_model", side_effect=AssertionError("real asset read")), \
                    patch.object(adapter.importlib, "import_module", side_effect=AssertionError("real ORT import")):
                with self.assertRaises(ValueError):
                    self.create(name=failure, ort=ort)
            for session in ort.sessions:
                self.assertEqual(session.calls, [])

    def test_actual_execution_mode_change_rejected_before_facade(self):
        with patch.object(adapter, "_ACTIVE_COMPUTE_CONTEXT", self.context):
            injected = self.create()
        qualified = adapter.NiftiCpuSessionHandle(
            injected.session, pinned.runtime_contract(testing=False), injected.observed_runtime,
            injected.intent_sha256, injected.prepare_sha256, dict(pinned.ASSET),
            pinned.ASSET["onnx_sha256"], False, injected.sequential_mode,
            adapter._HANDLE_QUALIFIED)
        qualified.session.options.execution_mode = "ORT_PARALLEL"
        with patch.object(pinned, "SessionFacade", side_effect=AssertionError("facade must not run")):
            with self.assertRaisesRegex(ValueError, "runtime observation changed"):
                adapter.production_facade(qualified, self.intent, self.claim)

    def test_symlink_paths_rejected_before_asset_staging_or_ort(self):
        actual_parent = self.root / "real-parent"
        actual_parent.mkdir()
        linked_parent = self.root / "linked-parent"
        linked_parent.symlink_to(actual_parent, target_is_directory=True)
        with patch.object(adapter, "_ACTIVE_COMPUTE_CONTEXT", self.context), \
                patch.object(adapter.importlib, "import_module", side_effect=AssertionError("ORT import")):
            with self.assertRaisesRegex(ValueError, "nonsymlink"):
                adapter.create_nifti_cpu_session(self.intent, self.claim, self.context,
                    linked_parent / "model", ort_module=MockOrt(), stage_model=self.stage)
            self.assertEqual(self.stage_calls, [])

            linked_zip = linked_parent / "fixed.zip"
            with patch.object(adapter.control, "FIXED_ZIP", linked_zip), \
                    patch.object(adapter.control, "stage_model", side_effect=AssertionError("asset staging")):
                with self.assertRaisesRegex(ValueError, "nonsymlink"):
                    adapter.create_nifti_cpu_session(self.intent, self.claim, self.context,
                        self.root / "zip-link-reject")
            self.assertEqual(self.stage_calls, [])

            target = self.root / "synthetic.onnx"
            target.write_bytes(b"synthetic")

            def linked_model_stage(_zip_path, directory):
                model = directory / "model.onnx"
                model.symlink_to(target)
                return model

            with self.assertRaisesRegex(ValueError, "nonsymlink"):
                adapter.create_nifti_cpu_session(self.intent, self.claim, self.context,
                    self.root / "model-link-reject", ort_module=MockOrt(), stage_model=linked_model_stage)

    def test_unqualified_and_mock_real_confusion_rejected(self):
        fake = pinned.FakeSession()
        arbitrary = adapter.NiftiCpuSessionHandle(
            fake, pinned.runtime_contract(testing=False), {}, self.intent.sha256,
            adapter.scientific._json_digest(self.claim), dict(pinned.ASSET),
            pinned.ASSET["onnx_sha256"], False)
        for handle in (fake, pinned.RealSessionHandle(fake, {}), arbitrary):
            with self.subTest(handle=type(handle).__name__), self.assertRaisesRegex(ValueError, "production NIfTI"):
                adapter.production_facade(handle, self.intent, self.claim)
        with patch.object(adapter, "_ACTIVE_COMPUTE_CONTEXT", self.context):
            injected = self.create()
        forged = adapter.NiftiCpuSessionHandle(
            injected.session, pinned.runtime_contract(testing=False), injected.observed_runtime, injected.intent_sha256,
            injected.prepare_sha256, dict(pinned.ASSET), pinned.ASSET["onnx_sha256"],
            False, MockOrt.ExecutionMode.ORT_SEQUENTIAL, adapter._HANDLE_QUALIFIED)
        with self.assertRaisesRegex(ValueError, "fake session cannot claim real"):
            adapter.production_facade(forged, self.intent, self.claim)


if __name__ == "__main__":
    unittest.main()
