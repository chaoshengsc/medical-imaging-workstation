"""Synthetic, local regressions for safe ROI reload and VS15 identity receipts."""

import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pydicom
from pydicom.dataset import Dataset, FileDataset, FileMetaDataset

from p5_data_pipeline import SpatialContractViolation, verify_safe_roi_reload
from p5_download_and_prep_vs15 import (
    BATCH15_CASES,
    extract_and_pair_batch15,
    verify_batch15_isolation,
)


def _write_dicom(path, *, patient, study, series, sop, modality, mr_series=None, mr_sop=None):
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = (pydicom.uid.MRImageStorage if modality == "MR"
                                    else pydicom.uid.RTStructureSetStorage)
    meta.MediaStorageSOPInstanceUID = sop
    meta.TransferSyntaxUID = pydicom.uid.ExplicitVRLittleEndian
    ds = FileDataset(str(path), {}, file_meta=meta, preamble=b"\0" * 128)
    ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID = patient, study, series
    ds.SOPInstanceUID, ds.Modality = sop, modality
    if modality == "RTSTRUCT":
        ref_series = Dataset(); ref_series.SeriesInstanceUID = mr_series
        ref_study = Dataset(); ref_study.RTReferencedSeriesSequence = [ref_series]
        frame = Dataset(); frame.RTReferencedStudySequence = [ref_study]
        ds.ReferencedFrameOfReferenceSequence = [frame]
        roi = Dataset(); roi.ROINumber = 1; roi.ROIName = "TV"
        ds.StructureSetROISequence = [roi]
        image_ref = Dataset(); image_ref.ReferencedSOPInstanceUID = mr_sop
        polygon = Dataset(); polygon.ContourImageSequence = [image_ref]
        contour = Dataset(); contour.ReferencedROINumber = 1; contour.ContourSequence = [polygon]
        ds.ROIContourSequence = [contour]
    path.parent.mkdir(parents=True, exist_ok=True)
    ds.save_as(path, enforce_file_format=True)


class SafeROIRegression(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "VS-SEG-004_roi.npz"
        self.arr = np.zeros((2, 64, 64, 64), np.float32)
        self.arr[1, 0, 0, 0] = 1
        self.meta = {"patient_id": "VS-SEG-004", "tumor_type": "schwannoma",
                     "source_dataset": "TCIA_Vestibular_Schwannoma_SEG"}

    def write(self, *, meta=None, arr=None, safe=True):
        kwargs = {"roi_array": self.arr if arr is None else arr,
                  "metadata_json": np.array("legacy", dtype=object)}
        if safe:
            kwargs["metadata_bytes"] = np.frombuffer(json.dumps(self.meta if meta is None else meta).encode(), dtype=np.uint8)
        np.savez(self.path, **kwargs)

    def test_object_metadata_never_triggers_pickle_fallback(self):
        self.write(safe=False)
        original_load = np.load
        with patch("p5_classification_dataset.np.load", side_effect=lambda *a, **k:
                   original_load(*a, **k) if k.get("allow_pickle") is False else self.fail("pickle enabled")):
            with self.assertRaisesRegex(SpatialContractViolation, "without pickle"):
                verify_safe_roi_reload(self.path)
        self.path.with_suffix(".json").write_text(json.dumps(self.meta), encoding="utf-8")
        receipt = verify_safe_roi_reload(self.path)
        self.assertEqual(receipt["status"], "PASS_SAFE_RELOAD_VERIFIED")
        self.assertEqual(receipt["file_sha256"], hashlib.sha256(self.path.read_bytes()).hexdigest())

    def test_metadata_identity_and_mask_are_checked_by_reload(self):
        bad = [[], {**self.meta, "patient_id": "VS-SEG-005"},
               {**self.meta, "disease_class": "meningioma"}]
        for meta in bad:
            with self.subTest(meta=meta):
                self.write(meta=meta)
                with self.assertRaises(SpatialContractViolation):
                    verify_safe_roi_reload(self.path)
        for value in (0, 0.5):
            arr = self.arr.copy(); arr[1, 0, 0, 0] = value
            self.write(arr=arr)
            with self.assertRaises(SpatialContractViolation):
                verify_safe_roi_reload(self.path)

    def test_explicit_empty_control_is_safe_but_not_a_labeled_lesion(self):
        from p5_classification_dataset import DatasetContractViolation, LesionROIDataset
        self.path = self.path.with_name("case_202_contralateral_control_roi.npz")
        arr = self.arr.copy(); arr[1] = 0
        meta = {"patient_id": "case_202", "roi_kind": "WITHIN_PATIENT_LOCAL_ANATOMICAL_CONTROL",
                "status": "CANDIDATE_PENDING_REVIEW", "ground_truth_negative": False,
                "radiological_confirmation": False}
        self.write(meta=meta, arr=arr)
        self.assertEqual(verify_safe_roi_reload(self.path)["metadata"]["status"], "CANDIDATE_PENDING_REVIEW")
        with self.assertRaises(DatasetContractViolation):
            LesionROIDataset([self.path])
        self.write(meta={**meta, "ground_truth_negative": True}, arr=arr)
        with self.assertRaises(SpatialContractViolation):
            verify_safe_roi_reload(self.path)


class Batch15IdentityRegression(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        manifest, pairs, rois = [], [], []
        self.paths = {}
        for patient in BATCH15_CASES:
            num = int(patient[-3:]); study = f"1.2.3.{num}"; mr_uid = f"1.2.4.{num}"
            rt_uid = f"1.2.5.{num}"; mr_sop = f"1.2.6.{num}"; rt_sop = f"1.2.7.{num}"
            root = self.base / "dicom" / f"case_{num:03d}"
            mr = root / "T1" / "mr.dcm"; rt = root / "RTSTRUCT" / "rt.dcm"
            _write_dicom(mr, patient=patient, study=study, series=mr_uid, sop=mr_sop, modality="MR")
            _write_dicom(rt, patient=patient, study=study, series=rt_uid, sop=rt_sop,
                         modality="RTSTRUCT", mr_series=mr_uid, mr_sop=mr_sop)
            self.paths[patient] = (mr, rt)
            for modality, uid in (("MR", mr_uid), ("RTSTRUCT", rt_uid)):
                manifest.append({"patient_id": patient, "case_number": num, "modality": modality,
                                 "series_instance_uid": uid, "study_instance_uid": study, "image_count": 1})
            pairs.append({"patient_id": patient, "case_number": num, "t1_series_uid": mr_uid,
                          "t1_slice_count": 1, "paired_rtstruct_file": "rt.dcm", "target_roi_name": "TV"})
            rois.append({"patient_id": patient, "case_number": num, "roi_npz_path": f"{patient}_roi.npz",
                         "target_roi_name": "TV"})
            arr = np.zeros((2, 64, 64, 64), np.float32); arr[1, 0, 0, 0] = 1
            meta = {"patient_id": patient, "case_number": num, "tumor_type": "schwannoma",
                    "source_dataset": "TCIA_Vestibular_Schwannoma_SEG", "series_uid": mr_uid,
                    "target_roi_name": "TV"}
            out = self.base / "rois" / f"{patient}_roi.npz"; out.parent.mkdir(exist_ok=True)
            np.savez_compressed(out, roi_array=arr, metadata_bytes=np.frombuffer(json.dumps(meta).encode(), dtype=np.uint8))
        for name, obj in (("manifest.json", {"patients": BATCH15_CASES, "series": manifest}),
                          ("pairing.json", {"cases": pairs}),
                          ("roi_extraction_summary.json", {"cases": rois})):
            (self.base / name).write_text(json.dumps(obj), encoding="utf-8")

    def test_reads_real_headers_and_roi_before_verified_receipt(self):
        receipt = verify_batch15_isolation(self.base)
        self.assertEqual(receipt["status"], "ISOLATION_VERIFIED")
        self.assertEqual(receipt["dicom_headers_verified"], 30)

    def test_mismatched_patient_study_series_and_referenced_sop_fail(self):
        patient = BATCH15_CASES[0]
        mr, rt = self.paths[patient]
        for path, field, value in ((mr, "PatientID", "VS-SEG-203"),
                                   (mr, "StudyInstanceUID", "1.2.3.999"),
                                   (mr, "SeriesInstanceUID", "1.2.4.999"),
                                   (rt, "PatientID", "VS-SEG-203")):
            with self.subTest(field=field, path=path):
                ds = pydicom.dcmread(path); old = getattr(ds, field)
                setattr(ds, field, value); ds.save_as(path, enforce_file_format=True)
                with self.assertRaises(ValueError):
                    verify_batch15_isolation(self.base)
                setattr(ds, field, old); ds.save_as(path, enforce_file_format=True)
        ds = pydicom.dcmread(rt)
        ds.ROIContourSequence[0].ContourSequence[0].ContourImageSequence[0].ReferencedSOPInstanceUID = "1.2.6.999"
        ds.save_as(rt, enforce_file_format=True)
        with self.assertRaisesRegex(ValueError, "RTSTRUCT reference"):
            verify_batch15_isolation(self.base)

    def test_extract_rejects_misfiled_dicom_patient(self):
        for patient, (mr, rt) in self.paths.items():
            num = int(patient[-3:])
            for modality, source in (("MR", mr), ("RTSTRUCT", rt)):
                dest = self.base / "series-zips" / f"case_{num:03d}" / modality / "source.zip"
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(dest, "w") as archive:
                    archive.write(source, "image.dcm")
        mr, _ = self.paths[BATCH15_CASES[0]]
        ds = pydicom.dcmread(mr); ds.PatientID = "VS-SEG-203"
        ds.save_as(mr, enforce_file_format=True)
        dest = self.base / "series-zips" / "case_004" / "MR" / "source.zip"
        with zipfile.ZipFile(dest, "w") as archive:
            archive.write(mr, "image.dcm")
        for source_paths in self.paths.values():
            for source in source_paths:
                source.unlink()
        before = (self.base / "pairing.json").read_bytes()
        with self.assertRaisesRegex(ValueError, "DICOM patient"):
            extract_and_pair_batch15(self.base)
        self.assertEqual((self.base / "pairing.json").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
