"""Synthetic, offline counterexamples for the fixed research cohort freeze."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from p5_freeze_classification_cohort import freeze_cohort
from p5_prep_meningioma15 import TRAINING_MENINGIOMA_CASES
from p5_remind_batch import PATIENTS


class TestFreezeCohort(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        assets = self.root / "Annotation_Projects"
        remind = assets / "remind-glioma-batch15"
        (remind / "metadata").mkdir(parents=True)
        for name in ("clinical.xlsx", "getSeries-MR.json", "getSeries-SEG.json"):
            (remind / "metadata" / name).write_bytes(b"synthetic fixture")
        manifest = {"clinical_sha256": "synthetic-clinical-hash", "cases": [
            {"patient_id": p, "histopathology": "Glioblastoma", "who_grade": "4",
             "series": [{"modality": "MR", "series_instance_uid": f"1.2.{i}.1"},
                        {"modality": "SEG", "series_instance_uid": f"1.2.{i}.2"}]}
            for i, p in enumerate(PATIENTS)]}
        (remind / "manifest.json").write_text(json.dumps(manifest))
        (remind / "roi_extraction_summary.json").write_text(json.dumps({"exported": 15, "failed": 0}))
        groups = [
            ("tcia-vs-seg-batch15", [f"VS-SEG-{n:03d}" for n in range(4, 19)], "TCIA_Vestibular_Schwannoma_SEG", "schwannoma"),
            ("meningioma-training-batch15", TRAINING_MENINGIOMA_CASES, "BraTS2024_MEN_RT", "meningioma"),
            ("remind-glioma-batch15", PATIENTS, "ReMIND", "glioma"),
        ]
        self.rois = []
        for folder, patients, source, label in groups:
            directory = assets / folder / "rois"
            directory.mkdir(parents=True)
            for patient in patients:
                metadata = {"patient_id": patient, "source_dataset": source, "tumor_type": label}
                if label == "glioma":
                    i = PATIENTS.index(patient)
                    metadata.update(histopathology="Glioblastoma", who_grade="4",
                                    clinical_sha256="synthetic-clinical-hash",
                                    mr_series_uid=f"1.2.{i}.1", seg_series_uid=f"1.2.{i}.2")
                path = directory / f"{patient}_roi.npz"
                self.save(path, metadata)
                self.rois.append(path)
        # Pinned-source parsing itself has separate tests; this suite exercises
        # the downstream freeze after that gate passes, using no network.
        validator = patch("p5_freeze_classification_cohort.validate_cached_manifest")
        self.validator = validator.start()
        self.addCleanup(validator.stop)

    @staticmethod
    def save(path, metadata):
        array = np.zeros((2, 64, 64, 64), dtype=np.float32)
        array[1, 32, 32, 32] = 1
        encoded = np.frombuffer(json.dumps(metadata).encode(), dtype=np.uint8)
        np.savez_compressed(path, roi_array=array, metadata_bytes=encoded)

    def test_freeze_is_idempotent_and_hashes_every_roi(self):
        first = freeze_cohort(self.root)
        self.assertEqual(first, freeze_cohort(self.root))
        self.assertEqual(len(first["records"]), 45)
        self.assertEqual(first["split_audit"]["train_patients_count"], 30)
        self.assertEqual(first["source_only_baseline"]["correct"], 15)
        for record in first["records"]:
            self.assertEqual(record["sha256"], hashlib.sha256((self.root / record["path"]).read_bytes()).hexdigest())
        self.validator.assert_called()

    def test_changed_frozen_manifest_is_not_overwritten(self):
        freeze_cohort(self.root)
        path = self.root / "Annotation_Projects/classification-prototype-45/cohort.json"
        path.write_text("{\"changed\":true}\n")
        with self.assertRaisesRegex(ValueError, "Existing frozen cohort differs"):
            freeze_cohort(self.root)
        self.assertEqual(path.read_text(), "{\"changed\":true}\n")

    def test_wrong_roi_pathology_rejected_after_other_gates_pass(self):
        path = self.rois[-1]
        with np.load(path, allow_pickle=False) as data:
            metadata = json.loads(bytes(data["metadata_bytes"]).decode())
        metadata["histopathology"] = "Atypical meningioma"
        self.save(path, metadata)
        with self.assertRaisesRegex(ValueError, "ROI pathology disagrees"):
            freeze_cohort(self.root)

    def test_duplicate_patient_in_same_split_is_rejected(self):
        first = self.rois[30]
        second = self.rois[31]
        with np.load(second, allow_pickle=False) as data:
            metadata = json.loads(bytes(data["metadata_bytes"]).decode())
        self.save(first, metadata)
        with self.assertRaisesRegex(ValueError, "unique training|fixed patient filename"):
            freeze_cohort(self.root)

    def test_wrong_roi_series_identity_is_rejected(self):
        path = self.rois[-1]
        with np.load(path, allow_pickle=False) as data:
            metadata = json.loads(bytes(data["metadata_bytes"]).decode())
        metadata["mr_series_uid"] = "9.9.9"
        self.save(path, metadata)
        with self.assertRaisesRegex(ValueError, "clinical/series identity"):
            freeze_cohort(self.root)


if __name__ == "__main__":
    unittest.main()
