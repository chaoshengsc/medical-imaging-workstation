"""Bounded, MR-only geometry rounding evidence; never a product tolerance change."""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pydicom
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, MRImageStorage, generate_uid

import project_store
from dicom_geometry import POSITION_ATOL_MM, analyze_series, bounded_mr_grid_fit
from experiments import raidionics_case_runner as runner
from study_data import SeriesVolume

ROW = np.asarray((0.866025403784, 0.5, 0.0))
COLUMN = np.asarray((-0.353553390593, 0.612372435696, 0.707106781187))
NORMAL = np.cross(ROW, COLUMN)
NORMAL /= np.linalg.norm(NORMAL)


def make_stack(*, count=96, rows=256, columns=224, origin=(121.341, -33.51, 82.234),
               mode="rounded", declared_spacing=None, shuffled=False):
    study_uid, series_uid = generate_uid(), generate_uid()
    slices = []
    for index in range(count):
        position = np.asarray(origin, dtype=float) + NORMAL * (1.5 * index)
        iop = np.concatenate((ROW, COLUMN))
        if mode == "drift":
            position = position + ROW * (0.0006 * index)
        elif mode == "outlier" and index == count // 2:
            position = position + ROW * 0.005
        elif mode == "missing_interval" and index >= count // 2:
            position = position + NORMAL * 1.5
        elif mode == "uniform_missing" and index >= 0:
            position = np.asarray(origin, dtype=float) + NORMAL * (3.0 * index)
        elif mode == "low_precision":
            position = np.asarray([round(float(value), 2) for value in position])
        elif mode == "orientation_change" and index == count // 2:
            angle = 1e-5
            changed_row = np.cos(angle) * ROW + np.sin(angle) * COLUMN
            changed_column = -np.sin(angle) * ROW + np.cos(angle) * COLUMN
            iop = np.concatenate((changed_row, changed_column))
        if mode == "duplicate" and index == count // 2:
            position = np.asarray(origin, dtype=float) + NORMAL * (1.5 * (index - 1))
        if mode == "rounded":
            position = np.asarray([float(f"{value:.6g}") for value in position])
        dataset = SimpleNamespace(
            SOPClassUID=MRImageStorage,
            Modality="MR",
            StudyInstanceUID=study_uid,
            SeriesInstanceUID=series_uid,
            SOPInstanceUID=generate_uid(),
            InstanceNumber=count - index,
            ImageOrientationPatient=tuple(float(value) for value in iop),
            ImagePositionPatient=tuple(float(value) for value in position),
            PixelSpacing=(1.1, 0.9),
            Rows=rows,
            Columns=columns,
            pixel_array=np.full((rows, columns), 400 + index, dtype=np.int16),
        )
        if declared_spacing is not None:
            dataset.SpacingBetweenSlices = declared_spacing
        slices.append(dataset)
    return slices[::-1] if shuffled else slices


class BoundedMRGridTests(unittest.TestCase):
    def test_six_significant_digit_stack_has_full_volume_fit_proof(self):
        source_datasets = make_stack()
        geometry = analyze_series(source_datasets)
        self.assertIsNotNone(geometry.sort_indices)
        ordered = [source_datasets[index] for index in geometry.sort_indices]
        legacy = None
        if geometry.uniform_z_geometry_valid:
            source = SeriesVolume.from_datasets(source_datasets)
            legacy = source.affine
        affine, proof = bounded_mr_grid_fit(ordered, (96, 256, 224), legacy_affine=legacy)
        self.assertIsNotNone(proof)
        self.assertEqual(proof["algorithm"], "fixed-normal-ls-v1")
        self.assertEqual(proof["budget_mm"], POSITION_ATOL_MM)
        self.assertLessEqual(proof["max_origin_error_mm"], POSITION_ATOL_MM)
        self.assertLessEqual(proof["max_corner_error_mm"], POSITION_ATOL_MM)
        self.assertLessEqual(proof["max_full_grid_error_mm"], POSITION_ATOL_MM)
        self.assertEqual(proof["slice_count"], len(ordered))
        self.assertIn(proof["worst_sop_instance_uid"], {dataset.SOPInstanceUID for dataset in ordered})
        self.assertEqual(affine.shape, (4, 4))

    def test_explicit_opt_in_preserves_exact_legacy_affine_and_default_rejection(self):
        exact = make_stack(count=12, rows=8, columns=9, origin=(41.123, -73.456, 19.789), mode="exact")
        legacy = SeriesVolume.from_datasets(exact)
        opted = SeriesVolume.from_datasets(exact, allow_bounded_mr_grid=True)
        np.testing.assert_array_equal(opted.affine, legacy.affine)
        self.assertEqual(opted.geometry_binding["schema"], "dicom-space-v1")
        self.assertIsNone(opted.bounded_geometry_proof_json)

        rounded = make_stack(count=96, rows=8, columns=9, mode="rounded")
        strict = SeriesVolume.from_datasets(rounded)
        self.assertIsNone(strict.affine)
        fitted = SeriesVolume.from_datasets(rounded, allow_bounded_mr_grid=True)
        self.assertIsNotNone(fitted.affine)
        self.assertEqual(fitted.geometry_binding["schema"], "dicom-space-bounded-mr-v1")
        self.assertFalse(fitted.geometry.uniform_z_geometry_valid)

    def test_bounded_fit_rejects_drift_outlier_missing_duplicate_and_low_precision(self):
        cases = (
            ("drift", "full-volume physical error"),
            ("outlier", "full-volume physical error"),
            ("missing_interval", "irregular or missing"),
            ("duplicate", "duplicate or reversed"),
            ("low_precision", "irregular or missing"),
            ("orientation_change", "per-slice orientation changes"),
            ("uniform_missing", "declared slice spacing"),
        )
        for mode, message in cases:
            with self.subTest(mode=mode):
                kwargs = {"declared_spacing": 1.5} if mode == "uniform_missing" else {}
                datasets = make_stack(mode=mode, **kwargs)
                geometry = analyze_series(datasets)
                if mode == "drift":
                    # Per-step residuals pass, but the product's single affine
                    # must reject their cumulative displacement too.
                    self.assertFalse(geometry.uniform_z_geometry_valid)
                if geometry.sort_indices is not None:
                    datasets = [datasets[index] for index in geometry.sort_indices]
                with self.assertRaisesRegex(ValueError, message):
                    bounded_mr_grid_fit(datasets, (96, 256, 224))

    def test_cumulative_drift_disables_patient_space_but_preserves_source_grid(self):
        datasets = make_stack(count=12, rows=8, columns=9, mode="drift")
        positions = np.asarray([item.ImagePositionPatient for item in datasets])
        normal = np.cross(ROW, COLUMN)
        steps = np.diff(positions, axis=0)
        inplane_steps = steps - np.dot(steps, normal)[:, None] * normal[None, :]
        self.assertLess(np.max(np.linalg.norm(inplane_steps, axis=1)), POSITION_ATOL_MM)
        self.assertGreater(np.linalg.norm(positions[-1] - positions[0] -
                                          1.5 * (len(datasets) - 1) * normal),
                           POSITION_ATOL_MM)
        source = SeriesVolume.from_datasets(datasets)
        self.assertIsNotNone(source.source_binding)
        self.assertEqual(source.volume.shape, (12, 8, 9))
        self.assertFalse(source.geometry.uniform_z_geometry_valid)
        self.assertIsNone(source.affine)
        self.assertIsNone(source.geometry_binding)

        exact = SeriesVolume.from_datasets(
            make_stack(count=12, rows=8, columns=9, mode="exact"))
        self.assertTrue(exact.geometry.uniform_z_geometry_valid)
        self.assertIsNotNone(exact.affine)

    def test_decoded_grid_rejects_slice_corner_drift_with_valid_origins(self):
        from copy import deepcopy

        datasets = make_stack(count=3, rows=256, columns=224, mode="exact")
        baseline = SeriesVolume.from_datasets(datasets)
        self.assertIsNotNone(baseline.affine)

        spacing_changed = deepcopy(datasets)
        spacing_changed[1].PixelSpacing = (1.1, 0.9005)
        self.assertTrue(analyze_series(spacing_changed).inplane_spacing_valid)
        self.assertTrue(analyze_series(spacing_changed).uniform_z_geometry_valid)

        angle = 1e-5
        orientation_changed = deepcopy(datasets)
        changed_row = np.cos(angle) * ROW + np.sin(angle) * COLUMN
        changed_column = -np.sin(angle) * ROW + np.cos(angle) * COLUMN
        orientation_changed[1].ImageOrientationPatient = tuple(
            np.concatenate((changed_row, changed_column)))
        self.assertTrue(analyze_series(orientation_changed).uniform_z_geometry_valid)

        for changed in (spacing_changed, orientation_changed):
            with self.subTest(change=changed[1].PixelSpacing):
                source = SeriesVolume.from_datasets(changed)
                self.assertEqual(source.source_binding, baseline.source_binding)
                self.assertEqual(source.volume.shape, baseline.volume.shape)
                self.assertFalse(source.geometry.uniform_z_geometry_valid)
                self.assertIsNone(source.affine)
                self.assertIsNone(source.geometry_binding)

        small_change = deepcopy(datasets)
        small_change[1].PixelSpacing = (1.1, 0.900001)
        tolerated = SeriesVolume.from_datasets(small_change)
        self.assertTrue(tolerated.geometry.uniform_z_geometry_valid)
        self.assertIsNotNone(tolerated.affine)

    def test_finite_dicom_spacing_with_nonfinite_corner_is_rejected(self):
        datasets = make_stack(count=3, rows=3, columns=3, mode="exact")
        for dataset in datasets:
            dataset.PixelSpacing = (1e308, 1e308)
        source = SeriesVolume.from_datasets(datasets)
        self.assertIsNotNone(source.source_binding)
        self.assertFalse(source.geometry.uniform_z_geometry_valid)
        self.assertIsNone(source.affine)
        self.assertIsNone(source.geometry_binding)

    def test_tiny_orientation_change_is_rejected_even_on_small_matrix(self):
        datasets = make_stack(count=12, rows=8, columns=9, mode="orientation_change")
        with self.assertRaisesRegex(ValueError, "per-slice orientation changes"):
            bounded_mr_grid_fit(datasets, (12, 8, 9))

    def test_exact_two_slice_stack_keeps_legacy_affine_but_approximation_is_rejected(self):
        exact = make_stack(count=2, rows=8, columns=9, mode="exact")
        legacy = SeriesVolume.from_datasets(exact)
        self.assertIsNotNone(legacy.affine)
        opted = SeriesVolume.from_datasets(exact, allow_bounded_mr_grid=True)
        np.testing.assert_array_equal(opted.affine, legacy.affine)
        self.assertEqual(opted.geometry_binding["schema"], "dicom-space-v1")

        approximate = make_stack(count=2, rows=8, columns=9, mode="drift")
        approximate_legacy = SeriesVolume.from_datasets(approximate)
        self.assertTrue(approximate_legacy.geometry.uniform_z_geometry_valid)
        with self.assertRaisesRegex(ValueError, "at least three complete slices"):
            bounded_mr_grid_fit(approximate, (2, 8, 9), legacy_affine=approximate_legacy.affine)

    def test_shape_dimensions_must_be_positive_integers_and_not_booleans(self):
        datasets = make_stack(count=3, rows=8, columns=9, mode="exact")
        for shape in ((3.0, 8, 9), (3, True, 9)):
            with self.subTest(shape=shape):
                with self.assertRaisesRegex(ValueError, "nonempty 3-D source shape"):
                    bounded_mr_grid_fit(datasets, shape)

    def test_bad_geometry_is_rejected_before_pixel_decode(self):
        class HeaderOnly:
            def __init__(self, source):
                self.__dict__.update({key: value for key, value in vars(source).items()
                                      if key != "pixel_array"})

            @property
            def pixel_array(self):
                raise AssertionError("invalid geometry must reject before pixel decode")

        datasets = [HeaderOnly(dataset) for dataset in make_stack(
            count=8, rows=8, columns=9, mode="outlier")]
        with self.assertRaisesRegex(ValueError, "full-volume physical error"):
            SeriesVolume.from_datasets(datasets, allow_bounded_mr_grid=True)

    def test_research_binding_recomputes_proof_and_product_archive_rejects_it(self):
        source = SeriesVolume.from_datasets(
            make_stack(count=96, rows=8, columns=9, mode="rounded"), allow_bounded_mr_grid=True)
        rebuilt, _, _ = runner.source_key(source, allow_bounded_mr_grid=True)
        self.assertEqual(rebuilt.geometry_binding, source.geometry_binding)
        with self.assertRaises(project_store.ProjectError):
            project_store._validate_binding(source.source_binding, source.geometry_binding,
                                            source.study_uid, source.series_uid,
                                            project_store.ProjectLimits())

        proof = source.geometry_binding["fit_proof"]
        request = {"source_intent": {}, "shape_zyx": list(source.volume.shape),
                   "geometry_binding": source.geometry_binding, "source_binding": source.source_binding}
        runner._validate_request_geometry(request, source.source_binding)
        damaged = dict(proof)
        damaged["max_full_grid_error_mm"] = POSITION_ATOL_MM * 2
        request["geometry_binding"] = {**source.geometry_binding, "fit_proof": damaged}
        with self.assertRaisesRegex(ValueError, "exceeds the 0.001 mm budget"):
            runner._validate_request_geometry(request, source.source_binding)

        tampered_json = json.dumps(damaged, sort_keys=True, separators=(",", ":"))
        tampered = replace(source, bounded_geometry_proof_json=tampered_json)
        with self.assertRaisesRegex(ValueError, "source rebuild/identity/geometry rejected"):
            runner.source_key(tampered, allow_bounded_mr_grid=True)

    def test_frozen_source_intent_recomputes_rounded_geometry_from_fresh_dicoms(self):
        from tests.test_raidionics_case_runner import analytic_functions

        with tempfile.TemporaryDirectory(dir="/private/tmp") as temporary:
            base = Path(temporary)
            root = base / "dicom"
            root.mkdir()
            source = make_stack(count=12, rows=8, columns=9, mode="rounded", shuffled=True)
            inventory = []
            for index, item in enumerate(source):
                path = root / f"scrambled-{index}.dcm"
                meta = FileMetaDataset()
                meta.MediaStorageSOPClassUID = MRImageStorage
                meta.MediaStorageSOPInstanceUID = item.SOPInstanceUID
                meta.TransferSyntaxUID = ExplicitVRLittleEndian
                dataset = FileDataset(str(path), {}, file_meta=meta, preamble=b"\0" * 128)
                for name in ("SOPClassUID", "Modality", "StudyInstanceUID", "SeriesInstanceUID", "SOPInstanceUID",
                             "InstanceNumber", "ImageOrientationPatient", "ImagePositionPatient", "PixelSpacing", "Rows", "Columns"):
                    value = getattr(item, name)
                    if name in ("ImageOrientationPatient", "ImagePositionPatient", "PixelSpacing"):
                        value = list(value)
                    setattr(dataset, name, value)
                dataset.SamplesPerPixel = 1
                dataset.PhotometricInterpretation = "MONOCHROME2"
                dataset.BitsAllocated = dataset.BitsStored = 16
                dataset.HighBit = 15
                dataset.PixelRepresentation = 1
                dataset.PixelData = item.pixel_array.tobytes()
                pydicom.dcmwrite(path, dataset, enforce_file_format=True)
                inventory.append({"path": path.name, "bytes": path.stat().st_size,
                                  "sha256": runner.file_hash(path), "sop": str(item.SOPInstanceUID)})

            role = {"state": "confirmed", "sequence": "contrast-enhanced-t1-weighted", "basis": "source-manifest",
                    "study_uid": source[0].StudyInstanceUID, "series_uid": source[0].SeriesInstanceUID,
                    "sops": sorted(record["sop"] for record in inventory),
                    "inventory_digest": runner.digest(inventory)}
            role_path = base / "role.json"
            runner.write_json(role_path, role)
            intent = runner.SourceIntent(runner.json_bytes({
                "version": runner.INTENT_VERSION, "root": str(root), "files": inventory,
                "study_uid": role["study_uid"], "series_uid": role["series_uid"],
                "role_record": {"path": str(role_path), "bytes": role_path.stat().st_size,
                                "sha256": runner.file_hash(role_path)}, "mode": "fake"}))

            with patch.object(runner, "load_functions", return_value=(analytic_functions(), "d" * 64)):
                source_volume, _ = runner.read_intent_source(intent)
                self.assertEqual(source_volume.geometry_binding["schema"], "dicom-space-bounded-mr-v1")
                frozen = runner.prepare_intent(intent, base / "package")
                runner.validate_request(frozen.payload)
                runner.verify_intent_source(intent, frozen)


if __name__ == "__main__":
    unittest.main()
