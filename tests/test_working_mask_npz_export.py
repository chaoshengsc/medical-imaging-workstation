"""Working-layer standalone .npz export and safe reload acceptance tests.

Includes:
- Real MRI (VS-SEG-002, VS-SEG-003) UI export -> clear -> reload -> Undo roundtrips
- Valid empty working mask export & reload
- Source-bound series without patient-space affine export & reload (no fabricated affine)
- Read-only original AI layer export/import refusal (no silent fallback to working layer)
- Cancel / write-failure atomicity (existing file preserved intact)
- Pickle / object-dtype / oversized header / wrong member / wrong dtype / wrong shape /
  tampered SHA-256 / mismatched source_binding / mismatched geometry_binding / offline source refusal
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np
import pydicom
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian, MRImageStorage
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

import main
from constants import MANUAL_TRACK_LABEL
from project_store import (
    ProjectError,
    ProjectLimits,
    _hash,
    _json_bytes,
    export_working_mask_npz,
    import_working_mask_npz,
    load_working_mask_npz,
)

CASES = ROOT / "Annotation_Projects" / "recovered_vestibular_schwannoma_cases"


def _write_synthetic_dicom_series(
    folder: Path,
    *,
    study_uid: str = "1.2.826.0.1.3680043.10.910.1",
    series_uid: str = "1.2.826.0.1.3680043.10.910.1.1",
    modality: str = "MR",
    slices: int = 6,
    rows: int = 24,
    cols: int = 24,
    pixel_offset: int = 0,
    z_step: float = 2.0,
    non_uniform_z: bool = False,
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    sop_class = MRImageStorage if modality == "MR" else CTImageStorage
    for idx in range(slices):
        meta = FileMetaDataset()
        meta.MediaStorageSOPClassUID = sop_class
        meta.MediaStorageSOPInstanceUID = f"{series_uid}.{idx + 1}"
        meta.TransferSyntaxUID = ExplicitVRLittleEndian
        ds = FileDataset(str(folder / f"slice_{idx:03d}.dcm"), {}, file_meta=meta, preamble=b"\0" * 128)
        ds.is_little_endian = True
        ds.is_implicit_VR = False
        ds.SOPClassUID = sop_class
        ds.SOPInstanceUID = f"{series_uid}.{idx + 1}"
        ds.StudyInstanceUID = study_uid
        ds.SeriesInstanceUID = series_uid
        ds.Modality = modality
        ds.PatientID = "SYNTH-MASK-NPZ"
        ds.PatientName = "SYNTH^MASK"
        ds.InstanceNumber = idx + 1
        ds.Rows = rows
        ds.Columns = cols
        ds.SamplesPerPixel = 1
        ds.PhotometricInterpretation = "MONOCHROME2"
        ds.BitsAllocated = 16
        ds.BitsStored = 16
        ds.HighBit = 15
        ds.PixelRepresentation = 0
        ds.PixelSpacing = [1.0, 1.0]
        ds.ImageOrientationPatient = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0]
        z_pos = float(idx * z_step + (0.75 if non_uniform_z and idx == slices - 1 else 0.0))
        ds.ImagePositionPatient = [0.0, 0.0, z_pos]
        if modality == "CT":
            ds.RescaleSlope = 1.0
            ds.RescaleIntercept = -1000.0
            ds.RescaleType = "HU"
        arr = np.full((rows, cols), 150 + idx * 7 + pixel_offset, dtype=np.uint16)
        arr[rows // 4 : rows // 2, cols // 4 : cols // 2] = 420 + pixel_offset
        ds.PixelData = arr.tobytes()
        pydicom.dcmwrite(str(folder / f"slice_{idx:03d}.dcm"), ds, write_like_original=False)
    return folder


class WorkingMaskNPZExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.ini_path = str(self.base / "settings.ini")
        env_patch = patch.dict(os.environ, {"MUI_PROJECT_SETTINGS_INI": self.ini_path})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        settings_patch = patch(
            "annotation_lab.QSettings",
            side_effect=lambda *_: QSettings(self.ini_path, QSettings.IniFormat),
        )
        settings_patch.start()
        self.addCleanup(settings_patch.stop)
        self.info_calls = []
        self.warn_calls = []

        def record_info(*args, **kwargs):
            self.info_calls.append(args)
            return QMessageBox.Ok

        def record_warn(*args, **kwargs):
            self.warn_calls.append(args)
            return QMessageBox.Ok

        p_info = patch.object(QMessageBox, "information", side_effect=record_info)
        p_warn = patch.object(QMessageBox, "warning", side_effect=record_warn)
        p_quest = patch.object(QMessageBox, "question", return_value=QMessageBox.Yes)
        p_info.start()
        p_warn.start()
        p_quest.start()
        self.addCleanup(p_info.stop)
        self.addCleanup(p_warn.stop)
        self.addCleanup(p_quest.stop)

    def _new_viewer(self, *, dicom_dir: Path | None = None):
        v = main.MedicalViewer(
            project_dir=str(self.base / "projects"),
            autosave=False,
            restore_recent=False,
        )
        v.export_dir = str(self.base / "exports")
        v._kickoff_ai = lambda: None
        if dicom_dir is not None:
            v.load_data(str(dicom_dir))
            self.app.processEvents()
        self.addCleanup(lambda: (v.close(), self.app.processEvents()))
        return v

    def test_01_valid_and_empty_and_no_affine_roundtrips(self):
        """Non-empty multi-label, empty mask, and source-bound without affine roundtrip cleanly."""
        # 1. Standard geometry-bound series: multi-label organ layer + lesion layer + empty mask
        dcm_dir = _write_synthetic_dicom_series(self.base / "dcm_std", modality="CT")
        v = self._new_viewer(dicom_dir=dcm_dir)
        doc = v.study_document
        sid = v.active_series_uid
        record = doc.series[sid]

        # Test valid empty working mask export & reload first
        empty_npz = self.base / "exports" / "empty_organs.npz"
        self.assertTrue(v.btn_export_mask.isEnabled())
        self.assertTrue(v.export_working_mask(str(empty_npz)))
        self.assertTrue(empty_npz.is_file())
        with np.load(empty_npz, allow_pickle=False) as z:
            self.assertEqual(set(z.files), {"mask", "metadata_json"})
            self.assertEqual(z["mask"].dtype, np.uint8)
            self.assertEqual(z["mask"].shape, (6, 24, 24))
            self.assertEqual(int(np.count_nonzero(z["mask"])), 0)
            meta = json.loads(bytes(z["metadata_json"]).decode("utf-8"))
            self.assertEqual(meta["schema"], "miw-working-mask-v1")
            self.assertEqual(meta["voxel_count"], 0)
            self.assertEqual(meta["labels_present"], [])
            self.assertEqual(meta["source_binding"], record.source_binding)
            self.assertEqual(meta["geometry_binding"], record.geometry_binding)

        # Paint multi-label values on working-organs (label 1 and label 5)
        organ_mask = np.zeros((6, 24, 24), dtype=np.uint8)
        organ_mask[1, 3:6, 4:8] = 1
        organ_mask[3, 10:14, 10:15] = 5
        doc.replace_mask(sid, organ_mask, None, layer_id="working-organs", description="Seed organs")
        v._sync_committed_edit()

        organ_npz = self.base / "exports" / "multi_organs.npz"
        self.assertTrue(v.export_working_mask(str(organ_npz)))
        # Confirmation dialog includes path and format
        self.assertTrue(any(str(organ_npz) in str(call) and "NPZ" in str(call) for call in self.info_calls))

        # Import empty_npz over multi-label working-organs, then Undo back to multi-label,
        # then clear and import organ_npz, then Undo back to cleared!
        self.assertTrue(v.import_working_mask(str(empty_npz)))
        self.assertEqual(int(np.count_nonzero(v.volume_mask)), 0)
        v.btn_undo.click()
        self.app.processEvents()
        np.testing.assert_array_equal(v.volume_mask, organ_mask)

        v.clear_mask_and_annotations()
        self.app.processEvents()
        self.assertEqual(int(np.count_nonzero(v.volume_mask)), 0)

        self.assertTrue(v.import_working_mask(str(organ_npz)))
        np.testing.assert_array_equal(v.volume_mask, organ_mask)
        self.assertEqual(record.layers["working-organs"].provenance["origin"], "imported-working-mask")

        # Undo restores the cleared state
        v.btn_undo.click()
        self.app.processEvents()
        self.assertEqual(int(np.count_nonzero(v.volume_mask)), 0)

        # 2. Source-bound series lacking patient-space affine (non-uniform z spacing)
        dcm_no_affine = _write_synthetic_dicom_series(
            self.base / "dcm_no_affine",
            study_uid="1.2.826.0.1.3680043.10.910.2",
            series_uid="1.2.826.0.1.3680043.10.910.2.1",
            modality="MR",
            non_uniform_z=True,
        )
        v2 = self._new_viewer(dicom_dir=dcm_no_affine)
        doc2 = v2.study_document
        sid2 = v2.active_series_uid
        rec2 = doc2.series[sid2]
        self.assertIsNotNone(rec2.source_binding)
        self.assertIsNone(rec2.geometry_binding, "non-uniform z series must have no geometry_binding")
        self.assertIsNone(rec2.source.affine)

        idx_manual = v2.cb_layers.findData("working-manual")
        v2.cb_layers.setCurrentIndex(idx_manual)
        self.app.processEvents()
        doc2.edit_mask(sid2, np.ravel_multi_index(([2], [8], [9]), (6, 24, 24)), MANUAL_TRACK_LABEL, layer_id="working-manual")
        v2._sync_committed_edit()

        no_affine_npz = self.base / "exports" / "no_affine_manual.npz"
        self.assertTrue(v2.btn_export_mask.isEnabled())
        self.assertTrue(v2.export_working_mask(str(no_affine_npz)))
        loaded_no_affine = load_working_mask_npz(no_affine_npz)
        self.assertIsNone(loaded_no_affine["metadata"]["geometry_binding"], "must never fabricate affine")
        self.assertEqual(loaded_no_affine["metadata"]["source_binding"], rec2.source_binding)
        self.assertEqual(loaded_no_affine["metadata"]["lesion_id"], rec2.layers["working-manual"].lesion_id)

        v2.clear_mask_and_annotations()
        self.app.processEvents()
        self.assertEqual(int(np.count_nonzero(v2.volume_mask)), 0)
        self.assertTrue(v2.import_working_mask(str(no_affine_npz)))
        self.assertEqual(int(v2.volume_mask[2, 8, 9]), MANUAL_TRACK_LABEL)

    def test_02_readonly_ai_view_refuses_export_and_import_without_silent_fallback(self):
        """Viewing a read-only original AI layer disables buttons and refuses export/import."""
        dcm_dir = _write_synthetic_dicom_series(self.base / "dcm_ai")
        v = self._new_viewer(dicom_dir=dcm_dir)
        doc = v.study_document
        sid = v.active_series_uid

        # Seed working-organs with voxel (1,1,1) so we can detect any silent fallback export
        doc.edit_mask(sid, np.ravel_multi_index(([1], [1], [1]), (6, 24, 24)), 2, layer_id="working-organs")
        ai_mask = np.zeros((6, 24, 24), dtype=np.uint8)
        ai_mask[2, 5, 5] = 3
        ai_ver = doc.add_ai_result(sid, ai_mask, None, {"origin": "runtime-ai", "engine": "synth"})
        v._refresh_layer_controls()

        # Select read-only AI layer in UI
        ai_idx = v.cb_layers.findData(ai_ver)
        self.assertGreaterEqual(ai_idx, 0)
        v.cb_layers.setCurrentIndex(ai_idx)
        self.app.processEvents()
        self.assertEqual(v._display_layer_id, ai_ver)
        self.assertFalse(v.btn_export_mask.isEnabled())
        self.assertFalse(v.btn_import_mask.isEnabled())

        # Direct method call must also refuse and must NOT write a file or export working-organs
        out_path = self.base / "exports" / "should_not_exist.npz"
        self.assertFalse(v.export_working_mask(str(out_path)))
        self.assertFalse(out_path.exists())

        # Pure function with read-only layer_id must also raise ProjectError
        with self.assertRaisesRegex(ProjectError, "read-only"):
            export_working_mask_npz(doc, sid, out_path, layer_id=ai_ver)
        self.assertFalse(out_path.exists())

        # Switch back to working-organs -> export succeeds -> switch to AI view -> import refused
        w_idx = v.cb_layers.findData("working-organs")
        v.cb_layers.setCurrentIndex(w_idx)
        self.app.processEvents()
        self.assertTrue(v.btn_export_mask.isEnabled())
        valid_out = self.base / "exports" / "valid_working.npz"
        self.assertTrue(v.export_working_mask(str(valid_out)))

        v.cb_layers.setCurrentIndex(ai_idx)
        self.app.processEvents()
        self.assertFalse(v.import_working_mask(str(valid_out)))
        with self.assertRaisesRegex(ProjectError, "read-only"):
            import_working_mask_npz(doc, sid, valid_out, layer_id=ai_ver)

    def test_03_cancel_and_write_failure_preserve_existing_file(self):
        """Canceling save dialog or failing mid-write never corrupts or overwrites an existing .npz."""
        dcm_dir = _write_synthetic_dicom_series(self.base / "dcm_atomic")
        v = self._new_viewer(dicom_dir=dcm_dir)
        doc = v.study_document
        sid = v.active_series_uid
        doc.edit_mask(sid, np.ravel_multi_index(([0], [2], [3]), (6, 24, 24)), MANUAL_TRACK_LABEL, layer_id="working-manual")
        refresh_idx = v.cb_layers.findData("working-manual")
        v.cb_layers.setCurrentIndex(refresh_idx)
        self.app.processEvents()

        target = self.base / "exports" / "existing.npz"
        self.assertTrue(v.export_working_mask(str(target)))
        original_bytes = target.read_bytes()
        original_sha = hashlib.sha256(original_bytes).hexdigest()

        # 1. Cancel QFileDialog -> returns False, existing file untouched
        with patch.object(QFileDialog, "getSaveFileName", return_value=("", "")):
            self.assertFalse(v.export_working_mask(None))
        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), original_sha)

        # 2. Mutate mask and simulate failure during os.replace -> existing file untouched, temp cleaned
        doc.edit_mask(sid, np.ravel_multi_index(([4], [10], [10]), (6, 24, 24)), MANUAL_TRACK_LABEL, layer_id="working-manual")
        v._sync_committed_edit()
        with patch("project_store.os.replace", side_effect=OSError("disk full")):
            self.assertFalse(v.export_working_mask(str(target)))
        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), original_sha)
        leftover_tmps = list((self.base / "exports").glob(".miwmask-*.tmp"))
        self.assertEqual(leftover_tmps, [])

    def test_04_adversarial_and_mismatched_npz_rejected_fail_closed(self):
        """Rejects pickle/object arrays, oversized headers, wrong members/dtype/shape/digest, and wrong source/geometry."""
        dcm_a = _write_synthetic_dicom_series(self.base / "dcm_a", study_uid="1.2.3.10", series_uid="1.2.3.10.1")
        dcm_b_pixels = _write_synthetic_dicom_series(
            self.base / "dcm_b_pixels", study_uid="1.2.3.10", series_uid="1.2.3.10.1", pixel_offset=50
        )
        dcm_c_geom = _write_synthetic_dicom_series(
            self.base / "dcm_c_geom", study_uid="1.2.3.10", series_uid="1.2.3.10.1", z_step=3.5
        )
        v = self._new_viewer(dicom_dir=dcm_a)
        doc = v.study_document
        sid = v.active_series_uid
        idx_manual = v.cb_layers.findData("working-manual")
        v.cb_layers.setCurrentIndex(idx_manual)
        self.app.processEvents()
        doc.edit_mask(sid, np.ravel_multi_index(([2], [6], [6]), (6, 24, 24)), MANUAL_TRACK_LABEL, layer_id="working-manual")
        v._sync_committed_edit()
        before_mask = v.volume_mask.copy()
        before_rev = doc.revision

        good_npz = self.base / "exports" / "good.npz"
        export_working_mask_npz(doc, sid, good_npz, layer_id="working-manual")
        good_loaded = load_working_mask_npz(good_npz)
        good_meta = good_loaded["metadata"]

        def assert_rejected(bad_path: Path):
            with self.assertRaises(ProjectError):
                load_working_mask_npz(bad_path)
            self.assertFalse(v.import_working_mask(str(bad_path)))
            np.testing.assert_array_equal(v.volume_mask, before_mask)
            self.assertEqual(doc.revision, before_rev)

        # Case A: Object / pickle array inside mask.npy
        bad_pickle = self.base / "exports" / "bad_pickle.npz"
        obj_arr = np.empty((6, 24, 24), dtype=object)
        np.savez_compressed(
            bad_pickle,
            mask=obj_arr,
            metadata_json=np.frombuffer(_json_bytes(good_meta), dtype=np.uint8),
        )
        assert_rejected(bad_pickle)

        # Case B: Extra / unexpected archive member
        bad_members = self.base / "exports" / "bad_members.npz"
        np.savez_compressed(
            bad_members,
            mask=good_loaded["mask"],
            metadata_json=np.frombuffer(_json_bytes(good_meta), dtype=np.uint8),
            extra=np.zeros((2,), dtype=np.uint8),
        )
        assert_rejected(bad_members)

        # Case C: Wrong dtype (uint16 instead of uint8)
        bad_dtype = self.base / "exports" / "bad_dtype.npz"
        np.savez_compressed(
            bad_dtype,
            mask=good_loaded["mask"].astype(np.uint16),
            metadata_json=np.frombuffer(_json_bytes(good_meta), dtype=np.uint8),
        )
        assert_rejected(bad_dtype)

        # Case D: Wrong array shape vs metadata shape
        bad_shape = self.base / "exports" / "bad_shape.npz"
        np.savez_compressed(
            bad_shape,
            mask=np.zeros((4, 24, 24), dtype=np.uint8),
            metadata_json=np.frombuffer(_json_bytes(good_meta), dtype=np.uint8),
        )
        assert_rejected(bad_shape)

        # Case E: Tampered mask_sha256 digest
        bad_digest = self.base / "exports" / "bad_digest.npz"
        flipped = good_loaded["mask"].copy()
        flipped[0, 0, 0] ^= 1
        np.savez_compressed(
            bad_digest,
            mask=flipped,
            metadata_json=np.frombuffer(_json_bytes(good_meta), dtype=np.uint8),
        )
        assert_rejected(bad_digest)

        # Case F: Duplicate JSON keys in metadata_json
        bad_dup_json = self.base / "exports" / "bad_dup_json.npz"
        raw_json = _json_bytes(good_meta)
        dup_json = b'{"schema":"miw-working-mask-v1",' + raw_json[1:]
        np.savez_compressed(
            bad_dup_json,
            mask=good_loaded["mask"],
            metadata_json=np.frombuffer(dup_json, dtype=np.uint8),
        )
        assert_rejected(bad_dup_json)

        # Case G: Pre-read file size gate and oversized member / header limits
        with patch("project_store.zipfile.ZipFile", side_effect=AssertionError("must not open oversized file")), \
             patch("project_store.hashlib.sha256", side_effect=AssertionError("must not stream oversized file")):
            with self.assertRaisesRegex(ProjectError, "file size exceeds limit"):
                load_working_mask_npz(good_npz, limits=ProjectLimits(max_total_bytes=64))
        empty_file = self.base / "exports" / "zero_bytes.npz"
        empty_file.write_bytes(b"")
        with self.assertRaisesRegex(ProjectError, "file size exceeds limit"):
            load_working_mask_npz(empty_file)
        with self.assertRaisesRegex(ProjectError, "regular file"):
            load_working_mask_npz(self.base / "exports")
        with self.assertRaises(ProjectError):
            load_working_mask_npz(good_npz, limits=ProjectLimits(max_member_bytes=128))

        # Case H: Valid NPZ from another layer kind (lesion NPZ imported into working-organs)
        w_org_idx = v.cb_layers.findData("working-organs")
        v.cb_layers.setCurrentIndex(w_org_idx)
        self.app.processEvents()
        self.assertFalse(v.import_working_mask(str(good_npz)))
        v.cb_layers.setCurrentIndex(idx_manual)
        self.app.processEvents()

        # Case I: Valid NPZ imported into series with same UID/shape but tampered pixel digest
        v_pixels = self._new_viewer(dicom_dir=dcm_b_pixels)
        v_pixels.cb_layers.setCurrentIndex(v_pixels.cb_layers.findData("working-manual"))
        self.app.processEvents()
        self.assertFalse(v_pixels.import_working_mask(str(good_npz)))
        self.assertEqual(int(np.count_nonzero(v_pixels.volume_mask)), 0)

        # Case J: Valid NPZ imported into series with same pixels/UID but tampered geometry (z_step)
        v_geom = self._new_viewer(dicom_dir=dcm_c_geom)
        v_geom.cb_layers.setCurrentIndex(v_geom.cb_layers.findData("working-manual"))
        self.app.processEvents()
        self.assertFalse(v_geom.import_working_mask(str(good_npz)))
        self.assertEqual(int(np.count_nonzero(v_geom.volume_mask)), 0)

        # Case K: Offline series (source not connected) refuses import and export
        v.study_document.series[sid].source = None
        v._enter_offline_project_state()
        self.assertFalse(v.btn_export_mask.isEnabled())
        self.assertFalse(v.btn_import_mask.isEnabled())
        self.assertFalse(v.import_working_mask(str(good_npz)))
        with self.assertRaisesRegex(ProjectError, "connected"):
            import_working_mask_npz(v.study_document, sid, good_npz, layer_id="working-manual")

    def test_05_real_mri_vs_seg_export_clear_reload_undo_roundtrip(self):
        """Real MRI cases (VS-SEG-002, VS-SEG-003) standalone working mask export & reload roundtrip."""
        manifest_path = CASES / "manifest.json"
        if not manifest_path.is_file():
            self.skipTest(f"SKIP: recovered MRI manifest missing: {manifest_path}")
        cases = json.loads(manifest_path.read_text(encoding="utf-8"))["cases"]
        dicom_dirs = {case["patient_id"]: CASES / case["dicom_path"] for case in cases}

        for case_id in ("VS-SEG-002", "VS-SEG-003"):
            with self.subTest(case_id=case_id):
                folder = dicom_dirs.get(case_id)
                if folder is None or not folder.is_dir() or not any(folder.glob("*.dcm")):
                    self.skipTest(f"SKIP: recovered MRI DICOM missing: {case_id}: {folder}")
                v = self._new_viewer(dicom_dir=folder)
                doc = v.study_document
                sid = v.active_series_uid
                record = doc.series[sid]
                shape = v.volume_hu.shape
                center = tuple(s // 2 for s in shape)

                # Switch to working-manual and paint 3 distinct voxels across 3 slices
                v.cb_layers.setCurrentIndex(v.cb_layers.findData("working-manual"))
                self.app.processEvents()
                voxels = [
                    (center[0] - 1, center[1], center[2]),
                    (center[0], center[1] + 2, center[2] - 2),
                    (center[0] + 1, center[1] - 2, center[2] + 3),
                ]
                flat = np.ravel_multi_index(tuple( zip(*voxels, strict=True) ), shape)
                doc.edit_mask(sid, flat, MANUAL_TRACK_LABEL, layer_id="working-manual", cursor=center)
                v._sync_committed_edit()
                expected_mask = v.volume_mask.copy()
                expected_sha = _hash(memoryview(expected_mask).tobytes())

                npz_path = self.base / "exports" / f"{case_id}_working_manual.npz"
                self.assertTrue(v.btn_export_mask.isEnabled())
                self.assertTrue(v.export_working_mask(str(npz_path)))
                self.assertTrue(npz_path.is_file())

                # Verify standalone NPZ structure with allow_pickle=False
                loaded = load_working_mask_npz(npz_path)
                self.assertEqual(loaded["metadata"]["study_uid"], doc.study_uid)
                self.assertEqual(loaded["metadata"]["series_uid"], sid)
                self.assertEqual(loaded["metadata"]["layer_id"], "working-manual")
                self.assertEqual(loaded["metadata"]["lesion_id"], record.layers["working-manual"].lesion_id)
                self.assertEqual(loaded["metadata"]["shape"], list(shape))
                self.assertEqual(loaded["metadata"]["mask_sha256"], expected_sha)
                self.assertEqual(loaded["metadata"]["voxel_count"], 3)
                self.assertEqual(loaded["metadata"]["labels_present"], [MANUAL_TRACK_LABEL])
                self.assertEqual(loaded["metadata"]["source_binding"], record.source_binding)
                self.assertEqual(loaded["metadata"]["geometry_binding"], record.geometry_binding)
                np.testing.assert_array_equal(loaded["mask"], expected_mask)

                # Clear working mask in UI -> import standalone NPZ -> verify restored -> Undo -> verify cleared
                v.clear_mask_and_annotations()
                self.app.processEvents()
                self.assertEqual(int(np.count_nonzero(v.volume_mask)), 0)

                self.assertTrue(v.btn_import_mask.isEnabled())
                self.assertTrue(v.import_working_mask(str(npz_path)))
                np.testing.assert_array_equal(v.volume_mask, expected_mask)
                self.assertEqual(
                    record.layers["working-manual"].provenance["origin"],
                    "imported-working-mask",
                )
                self.assertEqual(
                    record.layers["working-manual"].provenance["mask_sha256"],
                    expected_sha,
                )

                # Undo the import -> returns to cleared state; Undo the clear -> returns to painted state
                self.assertTrue(v.btn_undo.isEnabled())
                v.btn_undo.click()
                self.app.processEvents()
                self.assertEqual(int(np.count_nonzero(v.volume_mask)), 0)

                v.btn_undo.click()
                self.app.processEvents()
                np.testing.assert_array_equal(v.volume_mask, expected_mask)


if __name__ == "__main__":
    unittest.main(verbosity=2)
