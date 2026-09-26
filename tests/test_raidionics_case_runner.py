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
        return image, [0, 0, 0, *image.shape]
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


if __name__ == "__main__":
    unittest.main()
