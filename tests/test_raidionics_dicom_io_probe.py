"""Synthetic disk/provenance controls; ignored cached backend not required."""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import nibabel as nib
import numpy as np
import pydicom

from experiments import raidionics_dicom_io_probe as probe

SCRIPT = Path(probe.__file__)
ERRORS = {
    "rescale_nonidentity": "nonidentity", "rescale_missing": "missing or invalid", "rescale_nonfinite": "nonfinite",
    "mixed_study": "source identity", "mixed_series": "source identity", "invalid_geometry": "geometry",
    "irregular_geometry": "geometry", "constant": "constant or zero", "zero": "constant or zero",
    "postclip_degenerate": "degenerate post-clipping", "alternate_lut": "alternate intensity",
    "realworld_mapping": "alternate intensity", "tamper": "bytes hash", "cross_source": "current source",
    "copied_sidecar": "sidecar", "wrong_affine": "full RAS affine", "contradictory_forms": "qform/sform",
    "scaling": "scaling", "units": "units", "nonbinary": "binary", "missing_file": "missing NIfTI",
}


class DiskRoundtripTests(unittest.TestCase):
    def test_three_physical_cases_decode_scrambled_dicom_and_reload_nifti(self):
        with tempfile.TemporaryDirectory() as directory:
            for case in probe.CASES:
                report = probe.run_case(Path(directory) / case, case)
                self.assertTrue(report["validation"]["accepted"])
                self.assertTrue(report["dicom"]["voxel_exact"])
                self.assertTrue(report["validation"]["reloaded_input_and_mask"])
                self.assertTrue(report["source_digest_unchanged"])
                paths = sorted((Path(directory) / case / "dicom").glob("*.dcm"))
                loaded = [pydicom.dcmread(path) for path in paths]
                # Geometry order conflicts with both names and misleading InstanceNumber.
                self.assertNotEqual([int(ds.InstanceNumber) for ds in loaded], sorted(int(ds.InstanceNumber) for ds in loaded))
                source, _ = probe.load_source(paths)
                self.assertEqual([int(ds.InstanceNumber) for ds in source.datasets], list(range(29, 0, -1)))
                self.assertEqual(source.volume.dtype, np.float32)
                self.assertFalse(source.volume.flags.writeable)
                self.assertEqual(len(source.source_binding["frames"]), 29)
                if case == "oblique":
                    self.assertGreater(report["validation"]["fresh_mask_affine_max_delta_mm"], 1e-7)
                    self.assertLess(report["validation"]["fresh_mask_affine_max_delta_mm"], probe.AFFINE_ATOL_MM)

    def test_preflight_controls_reject_specific_failure_before_pipeline(self):
        with tempfile.TemporaryDirectory() as directory:
            for case in probe.NEGATIVES[:12]:
                with self.subTest(case=case), patch.object(probe, "process_input", side_effect=AssertionError("fake must not start")) as processing:
                    with self.assertRaisesRegex(ValueError, ERRORS[case]):
                        probe.run_case(Path(directory) / case, functions={"never": "execute"}, negative=case)
                    processing.assert_not_called()

    def test_fresh_nifti_storage_axis_dtype_and_forms_are_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.nii"
            data = np.arange(24, dtype=np.float32).reshape(2, 3, 4)
            affine = np.eye(4)
            affine[:3, 3] = [41.123, -73.456, 19.789]
            probe.save_nifti(path, data, affine)
            image, reloaded = probe.fresh_nifti(path, data.shape, np.float32, affine, data)
            self.assertIsNotNone(image.dataobj)
            np.testing.assert_array_equal(reloaded, data)
            self.assertFalse(np.shares_memory(reloaded, data))
            for actual, dtype, expected in ((data[:, ::-1], np.float32, data), (data.astype(np.int16), np.float32, data)):
                probe.save_nifti(path, actual, affine)
                with self.assertRaises(ValueError):
                    probe.fresh_nifti(path, data.shape, dtype, affine, expected)

    def test_current_rescale_and_full_sop_set_cannot_hide_behind_stored_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = probe.write_fixture(root / "dicom", "axial")
            before, rescale = probe.load_source(paths)
            ds = pydicom.dcmread(paths[0])
            ds.RescaleSlope = 2
            ds.save_as(paths[0], enforce_file_format=True)
            # Product MR binding deliberately omits rescale; research wrapper must reject.
            direct = probe.SeriesVolume.from_datasets([pydicom.dcmread(p) for p in paths])
            self.assertEqual(before.source_binding, direct.source_binding)
            with self.assertRaisesRegex(ValueError, "nonidentity"):
                probe.load_source(paths)
            ds.RescaleSlope = 1
            ds.save_as(paths[0], enforce_file_format=True)
            after, after_rescale = probe.load_source(paths)
            self.assertEqual(rescale, after_rescale)
            incomplete = probe.SeriesVolume.from_datasets([pydicom.dcmread(p) for p in paths[1:]])
            with self.assertRaisesRegex(ValueError, "full synthetic SOP"):
                probe.source_oracle(incomplete, "axial")
            self.assertEqual(after.volume.shape, (29, 37, 32))

    def test_self_consistent_old_pipeline_metadata_rejected_against_current_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = probe.write_fixture(root / "dicom", "axial")
            trusted, _, markers = probe.build_artifacts(root, paths, "axial")
            for field, value in (("pipeline_scope", {"source_commit": "old"}),
                                 ("preprocessing_contract", {"normalization": "old"})):
                wrong = copy.deepcopy(trusted)
                wrong["request"][field] = value
                wrong["request_digest"] = probe.digest_json(wrong["request"])
                (root / "artifacts" / "provenance.json").write_text(json.dumps(wrong))
                with self.assertRaisesRegex(ValueError, "current source/request"):
                    probe.validate_artifacts(root / "artifacts", paths, "axial", wrong, markers)

    def test_loaded_input_flows_through_fake_functions_and_original_stays_immutable(self):
        """Test substitutions prove dataflow, without claiming fixed-source execution."""
        seen = []

        def crop(image):
            seen.append(image.get_filename())
            values = image.get_fdata().copy()
            image.get_fdata()[:] = -99  # emulate upstream cache mutation after defensivecopy.
            return nib.Nifti1Image(values, image.affine), [0, 0, 0, *values.shape]

        def fake_patch(data, session, _):
            self.assertEqual(data.shape, (1, 32, 37, 29, 1))
            self.assertGreater(float(data.max()), .9)
            padded = np.pad(data, ((0, 0), (0, 128), (0, 123), (0, 131), (0, 0)), mode="edge")
            return session.run(None, {"input": padded})[0][0, :32, :37, :29]

        functions = {
            "crop_background_minimum": crop,
            "NibabelResampler": lambda **kwargs: SimpleNamespace(resample=lambda volume: volume),
            "intensity_clipping": lambda values, _: np.maximum(values, 0),
            "intensity_normalization": lambda values, _: ((values - values.min()) / np.ptp(values)).astype(np.float32),
            "__run_predictions_patch": fake_patch,
            "__resample_predictions": lambda result, *args: result,
            "ensure_orthonormal_direction": lambda image: image,
        }
        with tempfile.TemporaryDirectory() as directory:
            report = probe.run_case(Path(directory) / "job", functions=functions, source_scope="test-function-substitutions-only")
            self.assertTrue(report["source_digest_unchanged"])
            self.assertTrue(report["processing"]["crop_cache_mutated"])
            self.assertEqual(report["processing"]["fake_calls"], [[1, 160, 160, 160, 1]])
            self.assertEqual(len(seen), 1)
            self.assertTrue(seen[0].endswith("artifacts/input.nii"))


class CLINegativeTests(unittest.TestCase):
    def test_known_bad_actual_cli_exit2_with_specific_errors_and_no_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            for case in probe.NEGATIVES:
                with self.subTest(case=case):
                    run_dir = Path(directory) / case
                    run = subprocess.run([sys.executable, str(SCRIPT), "--io-only", "--case", case, "--run-dir", str(run_dir)], capture_output=True, text=True)
                    self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                    report = json.loads((run_dir / "report.json").read_text())
                    self.assertEqual(report["exit_status"], 2)
                    self.assertIn(ERRORS[case], report["error"])

    def test_existing_directory_cli_preserves_evidence_and_missing_cache_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = root / "report.json"
            evidence.write_bytes(b"original evidence\n")
            run = subprocess.run([sys.executable, str(SCRIPT), "--io-only", "--run-dir", str(root)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 2)
            self.assertEqual(evidence.read_bytes(), b"original evidence\n")
            self.assertIsNone(json.loads(run.stdout)["report"])
            self.assertFalse(json.loads(run.stdout)["report_written"])
            fresh = root / "missing-cache-job"
            run = subprocess.run([sys.executable, str(SCRIPT), "--source-root", str(root / "missing"), "--run-dir", str(fresh)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 2)
            self.assertIn("source_manifest.json", json.loads((fresh / "report.json").read_text())["error"])


if __name__ == "__main__":
    unittest.main()
