"""Synthetic regression tests for the labeled ROI dataset contract."""

import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from p5_classification_dataset import (
    DatasetContractViolation,
    LesionROIDataset,
    verify_patient_level_split,
)


class TestP5DatasetContract(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.counter = 0

    def write_roi(self, metadata, *, name=None, mask=None, companion=False):
        self.counter += 1
        path = self.root / (name or f"sample_{self.counter}.npz")
        arr = np.zeros((2, 64, 64, 64), dtype=np.float32)
        arr[1, 0, 0, 0] = 1
        if mask is not None:
            arr[1] = mask
        if companion:
            np.savez(path, roi_array=arr)
            path.with_suffix(".json").write_text(json.dumps(metadata), encoding="utf-8")
        else:
            encoded = np.frombuffer(json.dumps(metadata).encode(), dtype=np.uint8)
            np.savez(path, roi_array=arr, metadata_bytes=encoded)
        return path

    @staticmethod
    def meta(patient="VS-SEG-004", source="TCIA_Vestibular_Schwannoma_SEG"):
        return {"patient_id": patient, "tumor_type": "schwannoma", "source_dataset": source}

    def test_vs_aliases_overlap_and_sealed_cases(self):
        train = self.write_roi(self.meta(" case_004 "))
        val = self.write_roi(self.meta("TCIA_Vestibular_Schwannoma_SEG::vs-seg-004"))
        with self.assertRaisesRegex(DatasetContractViolation, "Patient leakage"):
            verify_patient_level_split([train], [val])
        for patient in (" case_203 ", "VS-SEG-203", "TCIA_Vestibular_Schwannoma_SEG::vs-seg-203"):
            with self.subTest(patient=patient):
                path = self.write_roi(self.meta(patient))
                with self.assertRaisesRegex(DatasetContractViolation, "Quarantined"):
                    LesionROIDataset([path], "train")

    def test_source_boundary(self):
        train = self.write_roi(self.meta("subject-004", "TCIA_Vestibular_Schwannoma_SEG"))
        val = self.write_roi(self.meta("subject-004", "another_dataset"))
        self.assertEqual(verify_patient_level_split([train], [val])["status"], "PASS")

    def test_derived_pilot_and_explicit_nontraining_status_are_rejected(self):
        metadata = {"case_id": "case_202_primary_lesion", "disease_class": "schwannoma",
                    "status": "PILOT_DEV_FIXTURE_NOT_FOR_TRAINING"}
        pilot = self.write_roi(metadata, name="case_202_lesion_roi.npz")
        self.assertEqual(LesionROIDataset([pilot]).records[0]["patient_key"], "VS-SEG-202")
        for split in ("train", "val"):
            with self.assertRaisesRegex(DatasetContractViolation, "Quarantined"):
                LesionROIDataset([pilot], split)
        for extra in ({"status": "PILOT_DEV_FIXTURE_NOT_FOR_TRAINING"},
                      {"usable_for_training": False}):
            path = self.write_roi({**self.meta("subject-dev", "another_dataset"), **extra})
            with self.assertRaisesRegex(DatasetContractViolation, "Quarantined"):
                LesionROIDataset([path], "train")
        derived_test = self.write_roi(self.meta("case_203_primary_lesion"))
        with self.assertRaisesRegex(DatasetContractViolation, "Quarantined"):
            LesionROIDataset([derived_test], "train")

    def test_known_id_cannot_escape_quarantine_through_source_or_prefix(self):
        cases = [
            ("TCIA/VS-SEG-203", "TCIA_Vestibular_Schwannoma_SEG", "Quarantined"),
            ("VS-SEG-203", "another_dataset", "conflicts"),
            ("case_203", "another_dataset", "conflicts"),
            ("VS-SEG-202", "another_dataset", "conflicts"),
            ("BraTS2024_MEN_RT::BraTS-MEN-RT-0498-1", "BraTS2024_MEN_RT", "Quarantined"),
            ("BraTS-MEN-RT-0498-1", "another_dataset", "conflicts"),
        ]
        for patient, source, message in cases:
            with self.subTest(patient=patient):
                path = self.write_roi(self.meta(patient, source))
                with self.assertRaisesRegex(DatasetContractViolation, message):
                    LesionROIDataset([path], "train")

    def test_metadata_identity_label_and_filename_conflicts(self):
        invalid = [
            [],
            {"patient_id": 4, "tumor_type": "schwannoma"},
            {"patient_id": "  ", "tumor_type": "schwannoma"},
            {**self.meta(), "case_id": "VS-SEG-005"},
            {**self.meta(), "disease_class": "meningioma"},
        ]
        for metadata in invalid:
            with self.subTest(metadata=metadata):
                with self.assertRaises(DatasetContractViolation):
                    LesionROIDataset([self.write_roi(metadata)])
        compatible = {**self.meta("case_004"), "case_id": " VS-SEG-004 ", "disease_class": "vestibular_schwannoma"}
        self.assertEqual(len(LesionROIDataset([self.write_roi(compatible)])), 1)
        mismatch = self.write_roi(self.meta("VS-SEG-004"), name="VS-SEG-203_roi.npz")
        with self.assertRaisesRegex(DatasetContractViolation, "Filename"):
            LesionROIDataset([mismatch])
        brats_meta = {"patient_id": "BraTS-MEN-RT-0002-1", "tumor_type": "meningioma", "source_dataset": "BraTS2024_MEN_RT"}
        brats_mismatch = self.write_roi(brats_meta, name="BraTS-MEN-RT-0498-1_roi.npz")
        with self.assertRaisesRegex(DatasetContractViolation, "Filename"):
            LesionROIDataset([brats_mismatch], "train")

    def test_mask_and_control_rejections(self):
        for value in (0, 0.5, np.nan):
            mask = np.zeros((64, 64, 64), dtype=np.float32)
            mask[0, 0, 0] = value
            with self.subTest(value=value):
                with self.assertRaises(DatasetContractViolation):
                    LesionROIDataset([self.write_roi(self.meta(), mask=mask)])
        for field, value in (
            ("ground_truth_negative", True),
            ("roi_kind", "WITHIN_PATIENT_LOCAL_ANATOMICAL_CONTROL"),
            ("status", "CANDIDATE_PENDING_REVIEW"),
        ):
            with self.subTest(field=field):
                with self.assertRaisesRegex(DatasetContractViolation, "control"):
                    LesionROIDataset([self.write_roi({**self.meta(), field: value})])

    def test_quarantined_evaluation_and_development_only_in_splits(self):
        cases = [
            ("BraTS-MEN-RT-0298-1", "BraTS2024_MEN_RT"),
            ("case_202", "TCIA_Vestibular_Schwannoma_SEG"),
            ("VS-SEG-002", "TCIA_Vestibular_Schwannoma_SEG"),
            ("case_003", "TCIA_Vestibular_Schwannoma_SEG"),
        ]
        for patient, source in cases:
            with self.subTest(patient=patient):
                path = self.write_roi(self.meta(patient, source))
                self.assertEqual(len(LesionROIDataset([path])), 1)
                for split in ("train", "val"):
                    with self.assertRaisesRegex(DatasetContractViolation, "Quarantined"):
                        LesionROIDataset([path], split)

    def test_changed_files_cannot_mix_array_with_stale_label(self):
        path = self.write_roi(self.meta(), companion=True)
        ds = LesionROIDataset([path])
        self.assertEqual(ds[0][1], 0)
        self.write_roi({**self.meta(), "tumor_type": "meningioma"}, name=path.name, companion=True)
        with self.assertRaisesRegex(DatasetContractViolation, "changed"):
            ds[0]

        path2 = self.write_roi(self.meta())
        ds2 = LesionROIDataset([path2])
        self.write_roi({**self.meta(), "tumor_type": "meningioma"}, name=path2.name)
        with self.assertRaisesRegex(DatasetContractViolation, "changed"):
            ds2[0]


if __name__ == "__main__":
    unittest.main()
