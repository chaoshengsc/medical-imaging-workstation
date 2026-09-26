"""General source contracts use generated arrays and FakeSession, never weights."""
from __future__ import annotations

import copy
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import nibabel as nib
import numpy as np
from pydicom.uid import MRImageStorage, generate_uid

from experiments import raidionics_case_runner as probe
from experiments import raidionics_dicom_io_probe as io
from study_data import SeriesVolume
from tumor_model_admission import MRISequenceEvidence, SequenceEvidenceState

PYTHON = "/opt/miniconda3/envs/dicom_gui/bin/python"


def series(shape=(5, 7, 9), constant=False):
    study, sequence = generate_uid(), generate_uid()
    frames = []
    for z in range(shape[0]):
        raw = np.full(shape[1:], 400, np.int16) if constant else (np.arange(np.prod(shape[1:]), dtype=np.int16).reshape(shape[1:]) + 400 + z * 50)
        frames.append(SimpleNamespace(SOPClassUID=MRImageStorage, Modality="MR", StudyInstanceUID=study,
                                     SeriesInstanceUID=sequence, SOPInstanceUID=generate_uid(), InstanceNumber=shape[0] - z,
                                     ImageOrientationPatient=(1., 0., 0., 0., 1., 0.),
                                     ImagePositionPatient=(41.123, -73.456, 19.789 + z), PixelSpacing=(1., 1.),
                                     Rows=shape[1], Columns=shape[2], RescaleSlope=1., RescaleIntercept=0., pixel_array=raw))
    return SeriesVolume.from_datasets(frames[::-1])


def evidence(source):
    _, key, _ = probe.source_key(source)
    return MRISequenceEvidence(SequenceEvidenceState.CONFIRMED, "contrast-enhanced-t1-weighted", "source-manifest", "a" * 64, key)


def analytic_functions():
    """Explicit cache-independent test substitutes, not upstream execution proof."""
    def crop(image):
        data = image.get_fdata()
        points = np.argwhere(data > 0)
        minimum, maximum = points.min(axis=0), points.max(axis=0) + 1
        slices = tuple(slice(a, b) for a, b in zip(minimum, maximum, strict=True))
        return nib.Nifti1Image(data[slices].copy(), image.affine), [*minimum, *maximum]
    class Resampler:
        def __init__(self, **kwargs):
            pass
        def resample(self, image):
            return image
    def clip(array, config):
        positive = np.maximum(array, 0)
        return np.minimum(positive, np.percentile(positive, 99.995))
    def normalize(array, config):
        return ((array - array.min()) / np.ptp(array)).astype(np.float32)
    def predict(data, session, config):
        shape = data.shape[1:4]
        padded = np.zeros((1, *[max(160, n) for n in shape], 1), np.float32)
        padded[:, :shape[0], :shape[1], :shape[2]] = data
        result = np.full((*padded.shape[1:4], 2), -100., np.float32)
        starts = [[0] if n <= 160 else [0, n - 160] for n in shape]
        for x in starts[0]:
            for y in starts[1]:
                for z in starts[2]:
                    window = (slice(x, x + 160), slice(y, y + 160), slice(z, z + 160))
                    output = session.run(None, {"input": padded[(slice(None), *window, slice(None))]})[0][0]
                    result[window] = np.maximum(result[window], output)
        return result[:shape[0], :shape[1], :shape[2]]
    def reconstruct(predictions, parameters, bbox, original, foreground, resampled):
        return (predictions >= parameters.training_optimal_thresholds).astype(np.uint8)
    return {"crop_background_minimum": crop, "NibabelResampler": Resampler, "intensity_clipping": clip,
            "intensity_normalization": normalize, "__run_predictions_patch": predict, "reconstruct_post_predictions": reconstruct}


class GeneralCaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="/private/tmp")
        self.root = Path(self.temp.name)
        self.source = series()
        self.package = self.root / "package"
        self.frozen = probe.prepare_package(self.source, evidence(self.source), self.package)

    def tearDown(self):
        self.temp.cleanup()

    def test_nonfixture_source_package_freezes_role_order_pixels_and_full_geometry(self):
        request, array, affine = probe.load_package(self.frozen, self.package)
        np.testing.assert_array_equal(array, self.source.volume)
        np.testing.assert_array_equal(affine, self.source.affine)
        self.assertEqual(request["shape_zyx"], [5, 7, 9])
        self.assertEqual(len(request["source_binding"]["frames"]), 5)
        self.assertEqual(request["role"]["basis"], "source-manifest")
        detached = self.frozen.payload
        detached["shape_zyx"][0] = 29
        self.assertEqual(self.frozen.payload["shape_zyx"][0], 5)
        with self.assertRaises(FileExistsError):
            probe.prepare_package(self.source, evidence(self.source), self.package)

    def test_missing_ambiguous_role_constant_category_and_unsupported_transforms_reject(self):
        good = evidence(self.source)
        for bad in (None, replace(good, state=SequenceEvidenceState.UNKNOWN), replace(good, basis="dicom-text"), replace(good, source_binding=None)):
            with self.assertRaisesRegex(ValueError, "T1-CE"):
                probe.prepare_package(self.source, bad, self.root / "bad")
        with self.assertRaisesRegex(ValueError, "degenerate"):
            probe.source_key(series(constant=True))
        for raw in (np.array([0, 1, 2]), np.array([0, 255])):
            with self.assertRaisesRegex(ValueError, "Annotation"):
                probe.volume_guard(raw)
        self.assertIsNone(probe.volume_guard(np.arange(26)))
        for change in ("rescale", "lut", "mapping"):
            source = series()
            if change == "rescale":
                source.datasets[0].RescaleSlope = 2.
            else:
                setattr(source.datasets[0], "ModalityLUTSequence" if change == "lut" else "RealWorldValueMappingSequence", [])
            with self.assertRaises(ValueError):
                probe.source_key(source)

    def test_current_request_role_source_geometry_config_and_package_tampering_reject(self):
        for key in ("role", "binding", "affine_lps", "config", "code_sha256"):
            bad = self.frozen.payload
            if key == "role":
                bad[key]["state"] = "unknown"
            elif key == "binding":
                bad[key]["source_digest"] = "f" * 64
            elif key == "affine_lps":
                bad[key][0][3] += 1
            elif key == "config":
                bad[key]["thresholds"] = [.4, .4]
            else:
                bad[key]["study_data.py"] = "0" * 64
            with self.subTest(key=key), self.assertRaises(ValueError):
                probe.validate_request(bad)
        with (self.package / "source.npy").open("ab") as stream:
            stream.write(b"changed")
        with self.assertRaisesRegex(ValueError, "source file hash"):
            probe.load_package(self.frozen, self.package)

    def test_named_main_metadata_and_per_patch_probability_fail_closed(self):
        data = np.zeros((1, 160, 160, 160, 1), np.float32)
        fake = probe.FakeSession()
        facade = probe.SessionFacade(fake)
        result = facade.run(None, {"input": data})[0]
        self.assertEqual(fake.calls[0]["outputs"], ["conv3d_36"])
        self.assertEqual(result.shape, (1, 160, 160, 160, 2))
        for bad in (True, 160., 159):
            fake = probe.FakeSession()
            with patch.object(fake, "get_inputs", return_value=[SimpleNamespace(name="input", type="tensor(float)", shape=["N", bad, 160, 160, 1])]):
                with self.assertRaisesRegex(ValueError, "metadata"):
                    probe.SessionFacade(fake)
        with self.assertRaisesRegex(ValueError, "real sessions"):
            probe.SessionFacade(object())
        for mode in ("nan", "sum", "range", "dtype", "shape"):
            fake = probe.FakeSession()
            bad = result.copy()
            if mode == "nan": bad.flat[0] = np.nan
            elif mode == "sum": bad[..., 1] = .5
            elif mode == "range": bad.flat[0] = 2
            elif mode == "dtype": bad = bad.astype(np.float64)
            else: bad = bad[:, :-1]
            with patch.object(fake, "run", return_value=[bad]), self.subTest(mode=mode), self.assertRaises(ValueError):
                probe.SessionFacade(fake).run(None, {"input": data})

    def test_160_split_merge_and_fresh_general_validation_without_truth_oracle(self):
        source = series((3, 4, 171))
        package = self.root / "wide"
        frozen = probe.prepare_package(source, evidence(source), package)
        output = self.root / "output"
        fake = probe.FakeSession()
        receipt = probe.compute_candidate(frozen, package, output, fake, analytic_functions(), "d" * 64)
        self.assertEqual(receipt["patch_count"], 2)
        result = probe.validate_candidate(frozen, package, output, receipt, "d" * 64)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["source_shape_zyx"], [3, 4, 171])
        image = nib.load(output / "candidate.nii")
        io.save_nifti(output / "candidate.nii", np.zeros(image.shape, np.uint8), image.affine)
        receipt["candidate_sha256"] = probe.file_hash(output / "candidate.nii")
        (output / "receipt.json").write_bytes(probe.json_bytes(receipt))
        self.assertTrue(probe.validate_candidate(frozen, package, output, receipt, "d" * 64)["accepted"])
        with self.assertRaisesRegex(ValueError, "source_scope"):
            probe.validate_candidate(frozen, package, output, receipt, "e" * 64)
        receipt["candidate_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "stale or tampered"):
            probe.validate_candidate(frozen, package, output, receipt, "d" * 64)

    def test_candidate_binary_affine_missing_and_changed_bytes_reject(self):
        output = self.root / "output"
        receipt = probe.compute_candidate(self.frozen, self.package, output, probe.FakeSession(), analytic_functions(), "d" * 64)
        path = output / "candidate.nii"
        original = path.read_bytes()
        for kind in ("binary", "affine", "missing", "tamper"):
            path.write_bytes(original)
            claimed = copy.deepcopy(receipt)
            if kind in ("binary", "affine"):
                image = nib.load(path)
                data = image.get_fdata().astype(np.uint8)
                affine = image.affine.copy()
                if kind == "binary": data.flat[0] = 2
                else: affine[1, 3] += 1
                io.save_nifti(path, data, affine)
                claimed["candidate_sha256"] = probe.file_hash(path)
            elif kind == "missing": path.unlink()
            else:
                path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
            (output / "receipt.json").write_bytes(probe.json_bytes(claimed))
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                probe.validate_candidate(self.frozen, self.package, output, claimed, "d" * 64)

    def test_receipt_strict_types_and_real_cli_is_disabled_before_scientific_import(self):
        job = {"stage": "compute", "nonce": "a" * 32, "python": PYTHON, "request": self.frozen.payload, "code_sha256": probe.code_hashes()}
        expected = {"version": probe.VERSION, "stage": "compute", "nonce": job["nonce"], "pid": 123, "pgid": 123,
                    "python": PYTHON, "job_sha256": "b" * 64, "request_digest": self.frozen.sha256,
                    "code_sha256": job["code_sha256"], "real_session_count": 0, "real_forward_count": 0, "status": "computed_fake_only",
                    "candidate": {k: "d" * 64 for k in ("request_digest", "input_nifti_sha256", "candidate_sha256", "receipt_sha256", "source_scope")}}
        expected["candidate"]["request_digest"] = self.frozen.sha256
        probe.check_receipt(expected, job, 123, "b" * 64)
        for change in ("partial", "bool", "wrong_nonce", "bad_hash"):
            bad = copy.deepcopy(expected)
            if change == "partial": bad["candidate"].pop("candidate_sha256")
            elif change == "bool": bad["real_session_count"] = False
            elif change == "wrong_nonce": bad["nonce"] = "c" * 32
            else: bad["candidate"]["receipt_sha256"] = "D" * 64
            with self.subTest(change=change), self.assertRaises(ValueError):
                probe.check_receipt(bad, job, 123, "b" * 64)
        script = "import runpy,sys;sys.argv=['runner','--real'];runpy.run_path(sys.argv[1] if False else " + repr(str(Path(probe.__file__))) + ",run_name='__main__')"
        completed = subprocess.run([PYTHON, "-S", "-c", script], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertIn("real execution disabled", completed.stdout)

    def test_supervisor_fail_closed_monitor_timeout_and_old_directory_preservation(self):
        # These bounded fault workers never read a package/cache/model.
        def command(stage, path):
            return [PYTHON, "-c", "import time;time.sleep(10)"]
        with patch.object(probe.control, "cleanup_group", side_effect=lambda process, grace: (process.kill(), process.wait(), {"process_group_absent": True, "leader_reaped": True})[-1]):
            blocked = probe.supervise_fake(self.frozen, self.package, self.root / "blocked", sampler=lambda *args: (_ for _ in ()).throw(RuntimeError("monitor failed")), command_factory=command)
            self.assertEqual(blocked["status"], "blocked")
            self.assertFalse(blocked["stages"][0]["go_sent"])
            timed = probe.supervise_fake(self.frozen, self.package, self.root / "timed", timeout=.1, sampler=lambda *args: 1, command_factory=command)
            self.assertEqual(timed["status"], "time_out")
        sentinel = self.root / "existing"
        sentinel.mkdir()
        (sentinel / "supervisor.json").write_bytes(b"previous")
        with self.assertRaises(FileExistsError):
            probe.supervise_fake(self.frozen, self.package, sentinel)
        self.assertEqual((sentinel / "supervisor.json").read_bytes(), b"previous")




def source_intent(root, *, mode="fake", missing_rescale=False, solid=False, partial_rescale=False):
    """Write only newly generated ClassicMR files and an external test declaration."""
    import pydicom
    from pydicom.dataset import FileDataset, FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian
    root.mkdir()
    generated = series()
    inventory = []
    for index, source in enumerate(generated.datasets[::-1]):
        path = root / (f"scrambled-{index}.dcm")
        meta = FileMetaDataset()
        meta.MediaStorageSOPClassUID = MRImageStorage
        meta.MediaStorageSOPInstanceUID = source.SOPInstanceUID
        meta.TransferSyntaxUID = ExplicitVRLittleEndian
        dataset = FileDataset(str(path), {}, file_meta=meta, preamble=b"\0" * 128)
        for key in ("SOPClassUID", "Modality", "StudyInstanceUID", "SeriesInstanceUID", "SOPInstanceUID", "InstanceNumber",
                    "ImageOrientationPatient", "ImagePositionPatient", "PixelSpacing", "Rows", "Columns", "RescaleSlope", "RescaleIntercept"):
            if (missing_rescale and key in ("RescaleSlope", "RescaleIntercept")) or (partial_rescale and key == "RescaleIntercept"):
                continue
            setattr(dataset, key, list(getattr(source, key)) if key in ("ImageOrientationPatient", "ImagePositionPatient", "PixelSpacing") else getattr(source, key))
        dataset.SamplesPerPixel = 1
        dataset.PhotometricInterpretation = "MONOCHROME2"
        dataset.BitsAllocated = dataset.BitsStored = 16
        dataset.HighBit = 15
        dataset.PixelRepresentation = 1
        raw = source.pixel_array
        if solid:
            raw = np.zeros_like(raw)
            if index in (1, 2, 3): raw[2:5, 3:6] = 1000
        dataset.PixelData = raw.tobytes()
        pydicom.dcmwrite(path, dataset, enforce_file_format=True)
        inventory.append({"path": path.name, "bytes": path.stat().st_size, "sha256": probe.file_hash(path), "sop": str(source.SOPInstanceUID)})
    role = {"state": "confirmed", "sequence": "contrast-enhanced-t1-weighted", "basis": "source-manifest",
            "study_uid": generated.study_uid, "series_uid": generated.series_uid,
            "sops": sorted(i["sop"] for i in inventory), "inventory_digest": probe.digest(inventory)}
    record = root.parent / (root.name + "-role.json")
    probe.write_json(record, role)
    return probe.SourceIntent(probe.json_bytes({"version": probe.INTENT_VERSION, "root": str(root), "files": inventory,
                                               "study_uid": generated.study_uid, "series_uid": generated.series_uid,
                                               "role_record": {"path": str(record), "bytes": record.stat().st_size, "sha256": probe.file_hash(record)}, "mode": mode}))


def analytic_worker(stage, path):
    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from experiments import raidionics_case_runner as p
def functions():
 from tests.test_raidionics_case_runner import analytic_functions
 return analytic_functions(), 'd'*64
p.load_functions=functions
raise SystemExit(p.worker(Path(sys.argv[1])))
"""
    return [PYTHON, "-c", script, str(path), str(Path(probe.__file__).parents[1])]


class SourceIntentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="/private/tmp")
        self.root = Path(self.temp.name)
        self.intent = source_intent(self.root / "dicom")
        self.functions_patch = patch.object(probe, "load_functions", return_value=(analytic_functions(), "d" * 64))
        self.functions_patch.start()

    def tearDown(self):
        self.functions_patch.stop()
        self.temp.cleanup()

    def test_full_inventory_external_role_and_fresh_verification_reject_tampering(self):
        package = self.root / "package"
        frozen = probe.prepare_intent(self.intent, package)
        probe.verify_intent_source(self.intent, frozen)
        bad_role = frozen.payload
        bad_role["role"]["basis"] = "human-reviewed-record"
        with self.assertRaisesRegex(ValueError, "fresh source/role"):
            probe.verify_intent_source(self.intent, probe.FrozenRequest(probe.json_bytes(bad_role)))
        self.assertEqual(frozen.payload["shape_zyx"], [5, 7, 9])
        self.assertEqual(frozen.payload["source_intent_digest"], self.intent.sha256)
        absent = source_intent(self.root / "absent-rescale", missing_rescale=True)
        absent_frozen = probe.prepare_intent(absent, self.root / "absent-package")
        self.assertEqual(absent_frozen.payload["intensity_contract"], "stored_values_no_encoded_transform")
        self.assertTrue(all(r["rescale"] is None for r in absent_frozen.payload["rescale"]))
        probe.verify_intent_source(absent, absent_frozen)
        bad = absent_frozen.payload
        bad["intensity_contract"] = "explicit_identity"
        with self.assertRaisesRegex(ValueError, "intensity branch"):
            probe.validate_request(bad)
        mixed = self.intent_source()
        delattr(mixed.datasets[0], "RescaleSlope")
        delattr(mixed.datasets[0], "RescaleIntercept")
        with self.assertRaisesRegex(ValueError, "mixed MR intensity"):
            probe.source_key(mixed)
        for pair in (("", 0), (float("nan"), 0), (2, 0)):
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                probe.mr_transform(SimpleNamespace(RescaleSlope=pair[0], RescaleIntercept=pair[1]))
        for invalid in ("mode", "duplicate", "traversal"):
            value = self.intent.payload
            if invalid == "mode": value["mode"] = "automatic"
            elif invalid == "duplicate": value["files"][1]["sop"] = value["files"][0]["sop"]
            else: value["files"][0]["path"] = "../outside.dcm"
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                probe.SourceIntent(probe.json_bytes(value))
        with self.assertRaisesRegex(ValueError, "explicit mode"):
            probe.supervise_source_intent(probe.SourceIntent(probe.json_bytes(dict(self.intent.payload, mode="real"))), self.root / "never")
        extra = self.root / "dicom" / "unexpected"
        extra.write_bytes(b"extra")
        with self.assertRaisesRegex(ValueError, "extra/missing"):
            probe.verify_intent_source(self.intent, frozen)
        extra.unlink()
        path = self.root / "dicom" / self.intent.payload["files"][0]["path"]
        original = path.read_bytes()
        path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        with self.assertRaisesRegex(ValueError, "bytes hash"):
            probe.verify_intent_source(self.intent, frozen)
        path.write_bytes(original)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "extra/missing"):
            probe.verify_intent_source(self.intent, frozen)

    def test_role_body_and_same_handle_changes_fail_before_prepare_freeze(self):
        value = self.intent.payload
        record = Path(value["role_record"]["path"])
        role = probe.read_json(record)
        role["sops"].pop()
        record.write_bytes(probe.json_bytes(role))
        value["role_record"].update(bytes=record.stat().st_size, sha256=probe.file_hash(record))
        with self.assertRaisesRegex(ValueError, "external T1-CE"):
            probe.prepare_intent(probe.SourceIntent(probe.json_bytes(value)), self.root / "bad")
        self.assertFalse((self.root / "bad").exists())
        path = self.root / "mutable"
        path.write_bytes(b"original")
        claim = {"bytes": 8, "sha256": probe.file_hash(path)}
        def mutate(stream):
            path.write_bytes(b"changed!")
            return stream.read()
        with self.assertRaisesRegex(ValueError, "changed during"):
            probe.read_claim(path, claim, mutate)
        link = self.root / "link"
        link.symlink_to(path)
        with self.assertRaisesRegex(ValueError, "nonsymlink"):
            probe.read_claim(link, claim, lambda stream: stream.read())

    def test_generated_three_stage_workers_and_prepare_failure_never_compute(self):
        # Real subprocesses; RSS/cleanup are explicitly test injected in sandbox.
        def cleanup(process, grace):
            if process.poll() is None: process.kill()
            process.wait()
            return {"process_group_absent": True, "leader_reaped": True}
        with patch.object(probe.control, "cleanup_group", side_effect=cleanup):
            report = probe.supervise_source_intent(self.intent, self.root / "run", sampler=lambda *args: 1, timeout=30, command_factory=analytic_worker)
            self.assertTrue(report["overall_accepted"], report)
            self.assertEqual([s["stage"] for s in report["stages"]], ["prepare", "compute", "verify"])
            self.assertTrue(all(s["go_sent"] for s in report["stages"]))
            self.assertTrue(all(s["receipt"]["real_session_count"] == 0 for s in report["stages"]))
            job = probe.read_json(self.root / "run" / "compute-job.json")
            result = probe.read_json(self.root / "run" / "compute-result.json")
            for field in ("runtime", "producer_session_count", "producer_forward_count"):
                bad_receipt = copy.deepcopy(result)
                bad_receipt["candidate"][field] = {"test_injected_ort": False} if field == "runtime" else 1
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, "mode/runtime"):
                    probe.check_receipt(bad_receipt, job, result["pid"], probe.file_hash(self.root / "run" / "compute-job.json"))
            prepare_job = probe.read_json(self.root / "run" / "prepare-job.json")
            prepared_result = probe.read_json(self.root / "run" / "prepare-result.json")
            bad_receipt = copy.deepcopy(prepared_result)
            bad_receipt["prepared_request"]["role"]["record_digest"] = "f" * 64
            with self.assertRaisesRegex(ValueError, "binding mismatch"):
                probe.check_receipt(bad_receipt, prepare_job, prepared_result["pid"], probe.file_hash(self.root / "run" / "prepare-job.json"))
            bad = source_intent(self.root / "partial-rescale", partial_rescale=True)
            report = probe.supervise_source_intent(bad, self.root / "rejected", sampler=lambda *args: 1, timeout=30, command_factory=analytic_worker)
            self.assertFalse(report["overall_accepted"])
            self.assertEqual(len(report["stages"]), 1)
            self.assertFalse((self.root / "rejected" / "compute-job.json").exists())
            self.assertIn("partial MR rescale", (self.root / "rejected" / "prepare-stdout.log").read_text())

    def test_shared_budget_cancel_and_monitor_failure_stop_at_prepare(self):
        def cleanup(process, grace):
            if process.poll() is None: process.kill()
            process.wait()
            return {"process_group_absent": True, "leader_reaped": True}
        hang = lambda stage, path: [PYTHON, "-c", "import time;time.sleep(10)"]
        def cancel(*args):
            raise KeyboardInterrupt()
        def failed(*args):
            raise RuntimeError("missing monitor")
        with patch.object(probe.control, "cleanup_group", side_effect=cleanup):
            for label, sampler, expected in (("timeout", lambda *args: 1, "time_out"), ("cancel", cancel, "cancelled"), ("monitor", failed, "blocked"), ("rss", lambda *args: 16 * 1024**3, "resource_limited")):
                report = probe.supervise_source_intent(self.intent, self.root / label, timeout=.1, sampler=sampler, command_factory=hang)
                self.assertEqual(report["status"], expected, report)
                self.assertEqual(len(report["stages"]), 1)
                self.assertFalse(report["overall_accepted"])
            def after_go(*args):
                if (self.root / "after-go" / "prepare-started.json").exists():
                    raise RuntimeError("monitor lost after GO")
                return 1
            report = probe.supervise_source_intent(self.intent, self.root / "after-go", timeout=30, interval=.005, sampler=after_go, command_factory=analytic_worker)
            self.assertEqual(report["status"], "blocked", report)
            self.assertTrue(report["stages"][0]["go_sent"])
            def after_prepare(stage, path):
                return analytic_worker(stage, path) if stage == "prepare" else hang(stage, path)
            report = probe.supervise_source_intent(self.intent, self.root / "shared", timeout=1.5, sampler=lambda *args: 1, command_factory=after_prepare)
            self.assertEqual(report["status"], "time_out", report)
            self.assertEqual([s["stage"] for s in report["stages"]], ["prepare", "compute"])
            self.assertLess(report["full_wall_seconds"], 2.)

    def test_mock_ort_factory_policy_named_output_and_provider_runtime_guards(self):
        value = self.intent.payload
        value["mode"] = "real"
        intent = probe.SourceIntent(probe.json_bytes(value))
        package = self.root / "package"
        frozen = probe.prepare_intent(intent, package)
        calls = []
        class MockSession(probe.FakeSession):
            def get_session_options(self):
                return calls[1][1]
            def disable_fallback(self):
                calls.append("disable_fallback")
        class MockORT:
            __version__ = "1.23.2"
            ExecutionMode = SimpleNamespace(ORT_SEQUENTIAL="sequential")
            SessionOptions = SimpleNamespace
            @staticmethod
            def get_available_providers():
                return ["AzureExecutionProvider", "CPUExecutionProvider"]
            @staticmethod
            def InferenceSession(path, *, sess_options, providers):
                calls.append((path, sess_options, providers))
                return MockSession()
        def stage(zip_path, directory):
            calls.append((str(zip_path), str(directory)))
            return directory / "model.onnx"
        with patch.object(probe.control, "stage_model", side_effect=stage), patch.object(probe.importlib, "import_module", side_effect=AssertionError("no real ORT import")):
            handle = probe.create_real_session(frozen, package, self.root / "model", ort_module=MockORT)
            self.assertTrue(handle.runtime["test_injected_ort"])
            options = calls[1][1]
            self.assertEqual((options.intra_op_num_threads, options.inter_op_num_threads, options.execution_mode), (1, 1, "sequential"))
            self.assertEqual(calls[1][2], ["CPUExecutionProvider"])
            self.assertEqual(calls[2], "disable_fallback")
            facade = probe.SessionFacade(handle)
            facade.run(None, {"input": np.zeros((1, 160, 160, 160, 1), np.float32)})
            self.assertEqual(handle.session.calls[0]["outputs"], ["conv3d_36"])
            with patch.object(handle.session, "get_providers", side_effect=[["CPUExecutionProvider"], ["GPU"]]):
                with self.assertRaisesRegex(ValueError, "after forward"):
                    facade.run(None, {"input": np.zeros((1, 160, 160, 160, 1), np.float32)})
            runtime = copy.deepcopy(handle.runtime)
            runtime["options"]["inter_op_num_threads"] = 2
            with self.assertRaisesRegex(ValueError, "runtime"):
                probe.SessionFacade(probe.RealSessionHandle(handle.session, runtime, handle._qualification))
            MockORT.__version__ = "wrong"
            with self.assertRaisesRegex(ValueError, "ORT version"):
                probe.create_real_session(frozen, package, self.root / "wrong-version", ort_module=MockORT)
        with self.assertRaisesRegex(ValueError, "factory-qualified"):
            probe.SessionFacade(probe.RealSessionHandle(probe.FakeSession(), probe.runtime_contract()))
        with self.assertRaisesRegex(ValueError, "fake session cannot"):
            probe.SessionFacade(probe.RealSessionHandle(probe.FakeSession(), probe.runtime_contract(), handle._qualification))
        with patch.object(probe.importlib, "import_module", side_effect=AssertionError("unwatched must not import ORT")):
            with self.assertRaisesRegex(ValueError, "monitored compute GO"):
                probe.create_real_session(frozen, package, self.root / "unwatched")
        with patch.object(probe.control, "stage_model", side_effect=AssertionError("unqualified must not stage")):
            solid = source_intent(self.root / "solid", mode="real", solid=True)
            with self.assertRaisesRegex(ValueError, "degenerate cropped"):
                probe.prepare_intent(solid, self.root / "solid-package")
            with self.assertRaisesRegex(ValueError, "explicit real"):
                probe.create_real_session(probe.prepare_package(self.intent_source(), evidence(self.intent_source()), self.root / "legacy"), self.root / "legacy", self.root / "never", ort_module=MockORT)

    def intent_source(self):
        return probe.read_intent_source(self.intent)[0]


if __name__ == "__main__":
    unittest.main()
