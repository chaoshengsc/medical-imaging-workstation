"""Tests for normal-startup session restore and recent-project safety contracts.

Covers:
1. Default MedicalViewer() constructor does not auto-restore; restore_recent=True
   restores the most recent successfully saved project; --data overrides restore;
   --no-restore skips restore.
2. Non-revision workspace changes (cursor, active series, active layer) on clean
   close are preserved and restored on next startup.
3. Missing/moved source directory retains offline project, annotations, masks,
   and Undo history while reporting unavailable source.
4. Same UID with modified pixel data is rejected; offline annotations retained.
5. Same UID and pixels with modified geometry is rejected; offline annotations retained.
6. Partial reconnection (multi-series study where one series is valid and one is
   missing/tampered) + unrelated series/studies in the same directory are ignored.
7. Corrupted .miwproj is rejected safely without crashing startup.
8. Malformed / oversized (>64 KiB) / wrong-schema QSettings hint is rejected safely.
9. Save failure, cancelled close on save failure, discard on save failure, and
   stale generation / mismatched revision save receipts never publish fake success.
10. Restoring a project never triggers AutoAIEngineThread (_kickoff_ai).
11. Two-process real MRI normal startup roundtrip on VS-SEG-002 and VS-SEG-003.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np
import pydicom
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, MRImageStorage, generate_uid
from PySide6.QtCore import QSettings
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QMessageBox

import main
from annotation_lab import _MAX_RECENT_SESSION_BYTES, _parse_recent_session_hint
from constants import AXIAL, CORONAL, MANUAL_TRACK_LABEL, SAGITTAL
from project_store import SaveReceipt, capture_project_snapshot, save_project_snapshot

CASES = ROOT / "Annotation_Projects" / "recovered_vestibular_schwannoma_cases"


def _write_mr_dcm(
    path: Path,
    *,
    study_uid: str,
    series_uid: str,
    inst: int,
    z_mm: float,
    pix_val: int = 100,
    shape: tuple[int, int] = (8, 10),
    pixel_spacing: tuple[float, float] = (1.5, 0.8),
    iop: tuple[float, ...] = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0),
    sop_uid: str | None = None,
) -> str:
    rows, cols = shape
    sop_uid = sop_uid or generate_uid()
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = MRImageStorage
    meta.MediaStorageSOPInstanceUID = sop_uid
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = FileDataset(str(path), {}, file_meta=meta, preamble=b"\0" * 128)
    ds.PatientID = "SYNTH_RESTORE"
    ds.PatientName = "SYNTH^RESTORE"
    ds.StudyInstanceUID = study_uid
    ds.SeriesInstanceUID = series_uid
    ds.SOPInstanceUID = sop_uid
    ds.SOPClassUID = MRImageStorage
    ds.Modality = "MR"
    ds.SeriesDescription = f"Series_{series_uid[-4:]}"
    ds.InstanceNumber = inst
    ds.ImagePositionPatient = [0.0, 0.0, float(z_mm)]
    ds.ImageOrientationPatient = [float(x) for x in iop]
    ds.PixelSpacing = [float(pixel_spacing[0]), float(pixel_spacing[1])]
    ds.SliceThickness = 2.0
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.Rows = rows
    ds.Columns = cols
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 1
    arr = np.full((rows, cols), pix_val, dtype=np.int16)
    arr[inst % rows, inst % cols] = pix_val + 50
    ds.PixelData = arr.tobytes()
    ds.save_as(str(path), write_like_original=False)
    return sop_uid


def _write_two_series_study(directory: Path) -> tuple[str, str, str]:
    study_uid = generate_uid()
    series_a = generate_uid()
    series_b = generate_uid()
    for idx, sid in enumerate((series_a, series_b)):
        for z in range(4):
            _write_mr_dcm(
                directory / f"s{idx}_{z}.dcm",
                study_uid=study_uid,
                series_uid=sid,
                inst=z + 1,
                z_mm=z * 2.0,
                pix_val=100 + idx * 30,
            )
    return study_uid, series_a, series_b


class RecentSessionRestoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.settings_path = str(self.root / "settings.ini")
        self.project_dir = self.root / "projects"
        self.project_dir.mkdir()
        settings_patch = patch(
            "annotation_lab.QSettings",
            side_effect=lambda *_: QSettings(self.settings_path, QSettings.IniFormat),
        )
        settings_patch.start()
        self.addCleanup(settings_patch.stop)
        self.warnings_shown: list[tuple[str, str]] = []
        self.infos_shown: list[tuple[str, str]] = []

        def _capture_warn(_parent, title, text, *_args, **_kwargs):
            self.warnings_shown.append((str(title), str(text)))
            return QMessageBox.Ok

        def _capture_info(_parent, title, text, *_args, **_kwargs):
            self.infos_shown.append((str(title), str(text)))
            return QMessageBox.Ok

        for name, handler in (
            ("warning", _capture_warn),
            ("information", _capture_info),
            ("question", lambda *_a, **_k: QMessageBox.No),
        ):
            p = patch.object(QMessageBox, name, side_effect=handler)
            p.start()
            self.addCleanup(p.stop)

    def _new_viewer(self, *, data_dir=None, autosave=False, restore_recent=False):
        kickoffs = []
        with patch.object(
            main.MedicalViewer, "_kickoff_ai", autospec=True, side_effect=lambda self_: kickoffs.append(self_.active_series_uid)
        ):
            viewer = main.MedicalViewer(
                data_dir=data_dir,
                project_dir=str(self.project_dir),
                autosave=autosave,
                restore_recent=restore_recent,
            )
        viewer._test_kickoffs = kickoffs
        viewer._kickoff_ai = lambda: kickoffs.append(viewer.active_series_uid)
        self.app.processEvents()
        self.addCleanup(lambda: (setattr(viewer, "_autosave_enabled", False), viewer.close(), self.app.processEvents()))
        return viewer

    def test_constructor_cli_and_clean_close_workspace_restore(self):
        dicom_a = self.root / "dicom_a"
        dicom_b = self.root / "dicom_b"
        dicom_a.mkdir()
        dicom_b.mkdir()
        study_a, ser_a1, ser_a2 = _write_two_series_study(dicom_a)
        study_b, ser_b1, _ = _write_two_series_study(dicom_b)

        v1 = self._new_viewer(autosave=False, restore_recent=False)
        self.assertIsNone(v1.study_document)
        v1.load_data(str(dicom_a))
        self.app.processEvents()
        doc = v1.study_document
        self.assertEqual(doc.study_uid, study_a)

        # Create a lesion layer on ser_a1 and paint a voxel; add an annotation on ser_a2
        v1._activate_series(ser_a1)
        lesion_layer = doc.create_lesion_layer(ser_a1, cursor=(2, 3, 4))
        doc.series[ser_a1].active_layer_id = lesion_layer
        doc.edit_mask(ser_a1, [2 * 80 + 3 * 10 + 4], MANUAL_TRACK_LABEL, layer_id=lesion_layer,
                      cursor=(2, 3, 4), view_plane=CORONAL)
        v1._sync_committed_edit()

        v1._activate_series(ser_a2)
        doc.edit_annotations(
            ser_a2,
            {"all": [], 1: [{"id": "ruler-1", "type": "ruler", "p1": [1.0, 1.0], "p2": [4.0, 5.0]}]},
            cursor=(1, 2, 3),
            view_plane=AXIAL,
        )
        v1._sync_committed_edit()
        self.assertTrue(v1.save_project())

        # Now perform non-revision workspace changes after save:
        # switch back to ser_a1, select lesion_layer, move cursor to [3, 5, 6], switch layout to 4-view
        v1._activate_series(ser_a1)
        idx = v1.cb_layers.findData(lesion_layer)
        v1.cb_layers.setCurrentIndex(idx)
        v1.current_3d_pos = [3, 5, 6]
        v1.switch_layout(2)
        v1.views[1]["cb_plane"].setCurrentIndex(SAGITTAL)
        self.assertEqual(doc.revision, doc.saved_revision)
        ev = QCloseEvent()
        v1.closeEvent(ev)
        self.assertTrue(ev.isAccepted())

        # 1) Default MedicalViewer() constructor (restore_recent=False) does NOT auto-restore
        v_default = self._new_viewer(autosave=False, restore_recent=False)
        self.assertIsNone(v_default.study_document)

        # 2) restore_recent=True restores the saved project, connected sources, and workspace state without running AI
        v_restored = self._new_viewer(autosave=False, restore_recent=True)
        self.assertEqual(v_restored._test_kickoffs, [])
        self.assertIsNotNone(v_restored.study_document)
        self.assertEqual(v_restored.study_document.study_uid, study_a)
        self.assertEqual(v_restored.active_series_uid, ser_a1)
        self.assertEqual(v_restored.current_3d_pos, [3, 5, 6])
        self.assertEqual(v_restored.study_document.series[ser_a1].active_layer_id, lesion_layer)
        self.assertEqual(int(v_restored.volume_mask[2, 3, 4]), MANUAL_TRACK_LABEL)
        self.assertEqual(v_restored._current_layout_mode(), 2)
        self.assertEqual(v_restored.views[1]["plane"], SAGITTAL)
        self.assertEqual(len(v_restored.study_document.history), 3)
        self.assertEqual(v_restored._last_restore_warnings, ())

        # Undo in restored session works across both series
        v_restored.btn_undo.click()
        self.app.processEvents()
        self.assertEqual(v_restored.active_series_uid, ser_a2)
        self.assertEqual(v_restored.study_document.series[ser_a2].annotations, {"all": []})

        # 3) Explicit data_dir overrides recent restore
        v_explicit = self._new_viewer(data_dir=str(dicom_b), autosave=False, restore_recent=True)
        self.assertIsNotNone(v_explicit.study_document)
        self.assertEqual(v_explicit.study_document.study_uid, study_b)
        self.assertIn(ser_b1, v_explicit.study_document.series)

        # 4) CLI parser supports --data and --no-restore
        parser = main.build_arg_parser()
        args_default, _ = parser.parse_known_args([])
        self.assertIsNone(args_default.data)
        self.assertFalse(args_default.no_restore)
        args_no_restore, _ = parser.parse_known_args(["--no-restore"])
        self.assertTrue(args_no_restore.no_restore)
        args_data, _ = parser.parse_known_args(["--data", str(dicom_b)])
        self.assertEqual(args_data.data, str(dicom_b))

    def test_missing_moved_tampered_and_partial_sources(self):
        dir_s1 = self.root / "series_1"
        dir_s2 = self.root / "series_2"
        dir_s1.mkdir()
        dir_s2.mkdir()
        study_uid = generate_uid()
        sid_1 = generate_uid()
        sid_2 = generate_uid()
        for z in range(4):
            _write_mr_dcm(dir_s1 / f"{z}.dcm", study_uid=study_uid, series_uid=sid_1, inst=z + 1, z_mm=z * 2.0, pix_val=120)
            _write_mr_dcm(dir_s2 / f"{z}.dcm", study_uid=study_uid, series_uid=sid_2, inst=z + 1, z_mm=z * 2.0, pix_val=220)

        viewer = self._new_viewer(autosave=False, restore_recent=False)
        viewer.load_data(str(dir_s1))
        viewer.load_data(str(dir_s2))
        doc = viewer.study_document
        self.assertEqual(set(doc.series), {sid_1, sid_2})
        doc.edit_mask(sid_1, [5], MANUAL_TRACK_LABEL, layer_id="working-manual")
        doc.series[sid_1].active_layer_id = "working-manual"
        doc.edit_mask(sid_2, [9], MANUAL_TRACK_LABEL, layer_id="working-manual")
        doc.series[sid_2].active_layer_id = "working-manual"
        viewer._sync_committed_edit()
        self.assertTrue(viewer.save_project())
        viewer.close()

        # Add an unrelated series of the same study and another study into dir_s1
        extra_same_study_sid = generate_uid()
        extra_other_study_uid = generate_uid()
        extra_other_sid = generate_uid()
        for z in range(4):
            _write_mr_dcm(
                dir_s1 / f"extra_same_{z}.dcm",
                study_uid=study_uid,
                series_uid=extra_same_study_sid,
                inst=z + 1,
                z_mm=z * 2.0,
                pix_val=300,
            )
            _write_mr_dcm(
                dir_s1 / f"extra_other_{z}.dcm",
                study_uid=extra_other_study_uid,
                series_uid=extra_other_sid,
                inst=z + 1,
                z_mm=z * 2.0,
                pix_val=400,
            )

        # Case A: Move dir_s2 away -> partial restore: sid_1 connected, sid_2 offline, extra series ignored
        moved_s2 = self.root / "series_2_moved"
        shutil.move(str(dir_s2), str(moved_s2))
        self.warnings_shown.clear()
        v_partial = self._new_viewer(autosave=False, restore_recent=True)
        self.assertEqual(set(v_partial.study_document.series), {sid_1, sid_2})
        self.assertIsNotNone(v_partial.study_document.series[sid_1].source)
        self.assertIsNone(v_partial.study_document.series[sid_2].source)
        self.assertEqual(v_partial.active_series_uid, sid_1)
        self.assertEqual(int(v_partial.study_document.series[sid_1].working_mask.flat[5]), MANUAL_TRACK_LABEL)
        self.assertEqual(int(v_partial.study_document.series[sid_2].working_mask.flat[9]), MANUAL_TRACK_LABEL)
        self.assertTrue(len(v_partial._last_restore_warnings) >= 1)
        self.assertTrue(len(self.warnings_shown) >= 1)
        v_partial.close()

        # Restore dir_s2, then tamper pixel data of sid_2 (same UID, modified pixel)
        shutil.move(str(moved_s2), str(dir_s2))
        dcm_file = dir_s2 / "0.dcm"
        ds = pydicom.dcmread(str(dcm_file))
        arr = np.frombuffer(ds.PixelData, dtype=np.int16).copy()
        arr[0] += 999
        ds.PixelData = arr.tobytes()
        ds.save_as(str(dcm_file))

        self.warnings_shown.clear()
        v_pix_mismatch = self._new_viewer(autosave=False, restore_recent=True)
        self.assertIsNotNone(v_pix_mismatch.study_document.series[sid_1].source)
        self.assertIsNone(v_pix_mismatch.study_document.series[sid_2].source)
        self.assertEqual(int(v_pix_mismatch.study_document.series[sid_2].working_mask.flat[9]), MANUAL_TRACK_LABEL)
        self.assertTrue(any("像素" in w or "pixel" in w.lower() for w in v_pix_mismatch._last_restore_warnings))
        v_pix_mismatch.close()

        # Restore original pixel of sid_2, then tamper geometry (PixelSpacing) of sid_2
        arr[0] -= 999
        ds.PixelData = arr.tobytes()
        ds.save_as(str(dcm_file))
        for p in dir_s2.glob("*.dcm"):
            d2 = pydicom.dcmread(str(p))
            d2.PixelSpacing = [3.0, 3.0]
            d2.save_as(str(p))

        self.warnings_shown.clear()
        v_geom_mismatch = self._new_viewer(autosave=False, restore_recent=True)
        self.assertIsNotNone(v_geom_mismatch.study_document.series[sid_1].source)
        self.assertIsNone(v_geom_mismatch.study_document.series[sid_2].source)
        self.assertEqual(int(v_geom_mismatch.study_document.series[sid_2].working_mask.flat[9]), MANUAL_TRACK_LABEL)
        self.assertTrue(any("几何" in w or "geometry" in w.lower() for w in v_geom_mismatch._last_restore_warnings))
        v_geom_mismatch.close()

        # Case B: Move dir_s1 away as well -> all series offline, offline document and annotations retained.
        # Closing the offline window must preserve prior layout/active_series_uid/source_dirs in QSettings
        # so that when dir_s1 returns, the next startup reconnects and restores workspace state.
        moved_s1 = self.root / "series_1_moved"
        shutil.move(str(dir_s1), str(moved_s1))
        shutil.rmtree(str(dir_s2))
        self.warnings_shown.clear()
        v_offline = self._new_viewer(autosave=False, restore_recent=True)
        self.assertIsNotNone(v_offline.study_document)
        self.assertIsNone(v_offline.volume_hu)
        self.assertEqual(set(v_offline.study_document.series), {sid_1, sid_2})
        self.assertEqual(int(v_offline.study_document.series[sid_1].working_mask.flat[5]), MANUAL_TRACK_LABEL)
        self.assertEqual(int(v_offline.study_document.series[sid_2].working_mask.flat[9]), MANUAL_TRACK_LABEL)
        self.assertEqual(len(v_offline.study_document.history), 2)
        self.assertFalse(v_offline.tool_btns["btn_brush"].isEnabled())
        self.assertTrue(len(self.warnings_shown) >= 1)
        ev_off = QCloseEvent()
        v_offline.closeEvent(ev_off)
        self.assertTrue(ev_off.isAccepted())

        shutil.move(str(moved_s1), str(dir_s1))
        v_reconnected = self._new_viewer(autosave=False, restore_recent=True)
        self.assertIsNotNone(v_reconnected.study_document.series[sid_1].source)
        self.assertEqual(v_reconnected.active_series_uid, sid_1)
        v_reconnected.close()
        shutil.rmtree(str(dir_s1))

    def test_corrupted_hint_and_corrupted_project_fail_closed(self):
        # 1. Pure hint parser negative cases
        for bad_raw in (
            "",
            "not json",
            "x" * (_MAX_RECENT_SESSION_BYTES + 10),
            json.dumps({"schema": 2, "project_path": "/tmp/a.miwproj", "study_uid": "1", "document_id": "d", "saved_revision": 0}),
            json.dumps({"schema": True, "project_path": "/tmp/a.miwproj", "study_uid": "1", "document_id": "d", "saved_revision": 0}),
            json.dumps({"schema": 1, "project_path": "relative/a.miwproj", "study_uid": "1", "document_id": "d", "saved_revision": 0}),
            json.dumps({"schema": 1, "project_path": "/tmp/a.txt", "study_uid": "1", "document_id": "d", "saved_revision": 0}),
            json.dumps({"schema": 1, "project_path": "/tmp/a.miwproj", "study_uid": "", "document_id": "d", "saved_revision": 0}),
            json.dumps({"schema": 1, "project_path": "/tmp/a.miwproj", "study_uid": "1", "document_id": "d", "saved_revision": -1}),
            json.dumps({"schema": 1, "project_path": "/tmp/a.miwproj", "study_uid": "1", "document_id": "d", "saved_revision": True}),
            '{"schema":1,"schema":1,"project_path":"/tmp/a.miwproj","study_uid":"1","document_id":"d","saved_revision":0}',
            '{"schema":1,"project_path":"/tmp/a.miwproj","study_uid":"1","document_id":"d","saved_revision":0,"extra":NaN}',
            json.dumps({
                "schema": 1,
                "project_path": "/tmp/a.miwproj",
                "study_uid": "1",
                "document_id": "d",
                "saved_revision": 0,
                "source_dirs": ["relative/dir"],
            }),
            json.dumps({
                "schema": 1,
                "project_path": "/tmp/a.miwproj",
                "study_uid": "1",
                "document_id": "d",
                "saved_revision": 0,
                "series_states": {"s1": {"cursor": [1, 2]}},
            }),
        ):
            with self.assertRaises(ValueError):
                _parse_recent_session_hint(bad_raw)

        # 2. Viewer startup with corrupted QSettings hint fails closed cleanly
        settings = QSettings(self.settings_path, QSettings.IniFormat)
        settings.setValue("recent_session", "{bad json")
        settings.sync()
        v_bad_hint = self._new_viewer(autosave=False, restore_recent=True)
        self.assertIsNone(v_bad_hint.study_document)
        self.assertTrue(len(v_bad_hint._last_restore_warnings) == 1)
        v_bad_hint.close()

        # 3. Viewer startup with corrupted .miwproj fails closed cleanly
        broken_proj = self.project_dir / "corrupted.miwproj"
        broken_proj.write_bytes(b"not a valid zip archive")
        settings.setValue(
            "recent_session",
            json.dumps({
                "schema": 1,
                "project_path": str(broken_proj),
                "study_uid": "1.2.3",
                "document_id": "doc-1",
                "saved_revision": 1,
                "source_dirs": [],
            }),
        )
        settings.sync()
        v_bad_proj = self._new_viewer(autosave=False, restore_recent=True)
        self.assertIsNone(v_bad_proj.study_document)
        self.assertTrue(len(v_bad_proj._last_restore_warnings) == 1)
        v_bad_proj.close()

    def test_save_failure_cancel_discard_and_stale_receipt_never_publish_fake_recent_session(self):
        dicom_a = self.root / "dicom_a"
        dicom_b = self.root / "dicom_b"
        dicom_a.mkdir()
        dicom_b.mkdir()
        study_a, ser_a1, _ = _write_two_series_study(dicom_a)
        study_b, ser_b1, _ = _write_two_series_study(dicom_b)

        viewer = self._new_viewer(autosave=True, restore_recent=False)
        viewer.load_data(str(dicom_a))
        doc_a = viewer.study_document
        doc_a.edit_mask(ser_a1, [2], MANUAL_TRACK_LABEL, layer_id="working-manual")
        viewer._sync_committed_edit()
        self.assertTrue(viewer.save_project())

        settings = QSettings(self.settings_path, QSettings.IniFormat)
        good_hint = _parse_recent_session_hint(settings.value("recent_session"))
        self.assertEqual(good_hint["study_uid"], study_a)
        expected_rev_a = doc_a.saved_revision
        self.assertEqual(good_hint["saved_revision"], expected_rev_a)

        # Now load study_b and make an edit, but force save_project_snapshot to fail
        viewer.load_data(str(dicom_b))
        doc_b = viewer.study_document
        doc_b.edit_mask(ser_b1, [3], MANUAL_TRACK_LABEL, layer_id="working-manual")
        viewer._sync_committed_edit()

        with patch("annotation_lab.save_project_snapshot", side_effect=OSError("disk full")):
            self.assertFalse(viewer.save_project())
            # Hint must still point to study_a
            after_fail_hint = _parse_recent_session_hint(settings.value("recent_session"))
            self.assertEqual(after_fail_hint["study_uid"], study_a)
            self.assertEqual(after_fail_hint["saved_revision"], expected_rev_a)

            # Cancel on close failure must not update recent_session
            viewer._choose_save_failure = lambda: "cancel"
            ev_cancel = QCloseEvent()
            viewer.closeEvent(ev_cancel)
            self.assertFalse(ev_cancel.isAccepted())
            after_cancel_hint = _parse_recent_session_hint(settings.value("recent_session"))
            self.assertEqual(after_cancel_hint["study_uid"], study_a)

            # Discard on close failure must not publish unsaved study_b
            viewer._choose_save_failure = lambda: "discard"
            ev_discard = QCloseEvent()
            viewer.closeEvent(ev_discard)
            self.assertTrue(ev_discard.isAccepted())
            after_discard_hint = _parse_recent_session_hint(settings.value("recent_session"))
            self.assertEqual(after_discard_hint["study_uid"], study_a)
            self.assertEqual(after_discard_hint["saved_revision"], expected_rev_a)

        # Verify stale generation / mismatched revision receipt cannot overwrite recent_session
        v2 = self._new_viewer(autosave=False, restore_recent=False)
        v2.load_data(str(dicom_b))
        doc_b2 = v2.study_document
        doc_b2.edit_mask(ser_b1, [1], MANUAL_TRACK_LABEL, layer_id="working-manual")
        snap_rev1 = capture_project_snapshot(doc_b2)
        path_b2 = v2._project_path_for_study(doc_b2.study_uid)
        receipt_rev1 = save_project_snapshot(snap_rev1, path_b2)
        # Advance doc_b2 to next revision before worker finishes
        doc_b2.edit_mask(ser_b1, [2], MANUAL_TRACK_LABEL, layer_id="working-manual")
        self.assertGreater(doc_b2.revision, receipt_rev1.revision)

        fake_worker = SimpleNamespace(
            generation=v2._save_generation,
            path=path_b2,
            snapshot=snap_rev1,
            error=None,
            receipt=receipt_rev1,
            deleteLater=lambda: None,
        )
        v2._save_worker = fake_worker
        with patch.object(v2, "sender", return_value=fake_worker):
            v2._on_save_worker_finished()
        # Because doc_b2.revision (2) != receipt_rev1.revision (1), recent_session must remain study_a
        after_stale_rev = _parse_recent_session_hint(settings.value("recent_session"))
        self.assertEqual(after_stale_rev["study_uid"], study_a)

        # Stale generation worker must also be ignored
        doc_b2_rev2_snap = capture_project_snapshot(doc_b2)
        receipt_rev2 = save_project_snapshot(doc_b2_rev2_snap, path_b2)
        stale_gen_worker = SimpleNamespace(
            generation=v2._save_generation - 1,
            path=path_b2,
            snapshot=doc_b2_rev2_snap,
            error=None,
            receipt=receipt_rev2,
            deleteLater=lambda: None,
        )
        v2._save_worker = stale_gen_worker
        with patch.object(v2, "sender", return_value=stale_gen_worker):
            v2._on_save_worker_finished()
        after_stale_gen = _parse_recent_session_hint(settings.value("recent_session"))
        self.assertEqual(after_stale_gen["study_uid"], study_a)

        # Mismatched receipt.document_id must also be ignored
        forged_receipt = SaveReceipt(
            path=receipt_rev2.path,
            document_id="wrong-doc-id",
            revision=doc_b2.revision,
            saved_at=receipt_rev2.saved_at,
        )
        forged_worker = SimpleNamespace(
            generation=v2._save_generation,
            path=path_b2,
            snapshot=doc_b2_rev2_snap,
            error=None,
            receipt=forged_receipt,
            deleteLater=lambda: None,
        )
        prior_saved_state = (doc_b2.saved_revision, doc_b2.saved_at, doc_b2.project_path)
        v2._save_worker = forged_worker
        with patch.object(v2, "sender", return_value=forged_worker):
            v2._on_save_worker_finished()
        self.assertEqual((doc_b2.saved_revision, doc_b2.saved_at, doc_b2.project_path),
                         prior_saved_state)
        self.assertIn('receipt does not match', v2._last_save_error)
        after_forged_doc = _parse_recent_session_hint(settings.value("recent_session"))
        self.assertEqual(after_forged_doc["study_uid"], study_a)
        v2.close()

    def test_real_mri_two_process_normal_startup_roundtrip(self):
        manifest_path = CASES / "manifest.json"
        if not manifest_path.is_file():
            self.skipTest(f"SKIP: recovered MRI manifest missing: {manifest_path}")
        cases = json.loads(manifest_path.read_text(encoding="utf-8"))["cases"]
        for case in cases:
            case_id = case["patient_id"]
            dicom_dir = CASES / case["dicom_path"]
            if not dicom_dir.is_dir() or not any(dicom_dir.glob("*.dcm")):
                self.skipTest(f"SKIP: recovered MRI DICOM missing: {case_id}: {dicom_dir}")
            with self.subTest(case_id=case_id):
                self._run_two_process_case(case_id, dicom_dir)

    def _run_two_process_case(self, case_id: str, dicom_dir: Path):
        case_tmp = self.root / f"subproc_{case_id}"
        case_tmp.mkdir(exist_ok=True)
        ini_path = case_tmp / "settings.ini"
        proj_dir = case_tmp / "projects"
        proj_dir.mkdir(exist_ok=True)
        state_file = case_tmp / "state.json"

        env = os.environ.copy()
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["MUI_PROJECT_SETTINGS_INI"] = str(ini_path)

        # Process 1: Load real MRI, create lesion layer, paint voxels across 3 planes, save, move cursor, close
        script_1 = """
import hashlib, json, os, sys
import numpy as np
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication, QMessageBox
import main
from constants import AXIAL, CORONAL, SAGITTAL, MANUAL_TRACK_LABEL

QMessageBox.warning = staticmethod(lambda *a, **k: QMessageBox.Ok)
QMessageBox.information = staticmethod(lambda *a, **k: QMessageBox.Ok)
QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.No)

app = QApplication([])
v = main.MedicalViewer(project_dir=sys.argv[2], autosave=True, restore_recent=False)
v._project_settings.setValue("directory", sys.argv[2])
v._project_settings.sync()
v._kickoff_ai = lambda: None
v.load_data(sys.argv[1])
app.processEvents()
doc = v.study_document
sid = v.active_series_uid
shape = v.volume_hu.shape
center = [s // 2 for s in shape]
lid = doc.create_lesion_layer(sid, cursor=tuple(center))
doc.series[sid].active_layer_id = lid
for idx, plane in enumerate((AXIAL, CORONAL, SAGITTAL)):
    z = center[0] - 1 + idx
    y = center[1] + idx
    x = center[2] - idx
    flat_idx = z * (shape[1] * shape[2]) + y * shape[2] + x
    doc.edit_mask(sid, [flat_idx], MANUAL_TRACK_LABEL, layer_id=lid, cursor=(z, y, x), view_plane=plane)
v._sync_committed_edit()
assert v.save_project(), "save_project failed"
# Move cursor after save and close cleanly
target_cursor = [center[0] + 2, center[1] - 3, center[2] + 4]
v.current_3d_pos = list(target_cursor)
v.switch_layout(2)
ev = QCloseEvent()
v.closeEvent(ev)
assert ev.isAccepted(), "closeEvent not accepted"

mask_digest = hashlib.sha256(np.ascontiguousarray(doc.series[sid].layers[lid].mask)).hexdigest()
vol_digest = hashlib.sha256(np.ascontiguousarray(doc.series[sid].source.volume)).hexdigest()
with open(sys.argv[3], "w", encoding="utf-8") as fh:
    json.dump({
        "study_uid": doc.study_uid,
        "document_id": doc.document_id,
        "series_uid": sid,
        "lesion_layer_id": lid,
        "project_path": doc.project_path,
        "mask_digest": mask_digest,
        "vol_digest": vol_digest,
        "nonzero": int(np.count_nonzero(doc.series[sid].layers[lid].mask)),
        "history_len": len(doc.history),
        "target_cursor": target_cursor,
    }, fh)
"""
        res1 = subprocess.run(
            [sys.executable, "-c", script_1, str(dicom_dir), str(proj_dir), str(state_file)],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(res1.returncode, 0, f"Process 1 failed for {case_id}:\nSTDOUT:\n{res1.stdout}\nSTDERR:\n{res1.stderr}")
        expected = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(expected["nonzero"], 3)
        self.assertEqual(expected["history_len"], 4)

        # Process 2: Directly execute `[sys.executable, str(ROOT / "main.py")]` (no -c wrapper).
        # A sitecustomize hook intercepts QApplication.exec() once main.py creates and shows
        # MedicalViewer, inspects the live restored state, clicks Undo, emits RESTORE_JSON, and exits.
        site_dir = case_tmp / "site_hook"
        site_dir.mkdir(parents=True, exist_ok=True)
        (site_dir / "sitecustomize.py").write_text(
            """
import hashlib, json
import numpy as np
from PySide6.QtWidgets import QApplication, QMessageBox

QMessageBox.warning = staticmethod(lambda *a, **k: QMessageBox.Ok)
QMessageBox.information = staticmethod(lambda *a, **k: QMessageBox.Ok)
QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.No)

def _inspect_and_exit(app=None):
    inst = QApplication.instance()
    inst.processEvents()
    viewers = [w for w in inst.topLevelWidgets() if type(w).__name__ == "MedicalViewer"]
    assert len(viewers) == 1, f"Expected 1 MedicalViewer, found {len(viewers)}"
    v = viewers[0]
    doc = v.study_document
    if doc is None:
        out = {"restored": False, "warnings": list(getattr(v, "_last_restore_warnings", ()))}
    else:
        sid = v.active_series_uid
        lid = doc.series[sid].active_layer_id
        mask_digest = hashlib.sha256(np.ascontiguousarray(doc.series[sid].layers[lid].mask)).hexdigest()
        vol_digest = hashlib.sha256(np.ascontiguousarray(doc.series[sid].source.volume)).hexdigest()
        restored_cursor = list(v.current_3d_pos)
        before_undo_len = len(doc.history)
        v.btn_undo.click()
        inst.processEvents()
        after_undo_len = len(doc.history)
        after_undo_nonzero = int(np.count_nonzero(doc.series[sid].layers[lid].mask))
        out = {
            "restored": True,
            "study_uid": doc.study_uid,
            "document_id": doc.document_id,
            "series_uid": sid,
            "lesion_layer_id": lid,
            "project_path": doc.project_path,
            "mask_digest": mask_digest,
            "vol_digest": vol_digest,
            "cursor": restored_cursor,
            "undo_cursor": list(v.current_3d_pos),
            "layout": v._current_layout_mode(),
            "before_undo_len": before_undo_len,
            "after_undo_len": after_undo_len,
            "after_undo_nonzero": after_undo_nonzero,
            "warnings": list(v._last_restore_warnings),
        }
    v._autosave_enabled = False
    v.close()
    inst.processEvents()
    print("RESTORE_JSON:" + json.dumps(out), flush=True)
    return 0

QApplication.exec = _inspect_and_exit
""",
            encoding="utf-8",
        )
        env2 = dict(env)
        existing_pp = env2.get("PYTHONPATH", "")
        env2["PYTHONPATH"] = f"{site_dir}{os.pathsep}{ROOT}" + (f"{os.pathsep}{existing_pp}" if existing_pp else "")

        res2 = subprocess.run(
            [sys.executable, str(ROOT / "main.py")],
            cwd=str(ROOT),
            env=env2,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(res2.returncode, 0, f"Process 2 (python main.py) failed for {case_id}:\nSTDOUT:\n{res2.stdout}\nSTDERR:\n{res2.stderr}")
        marker_line = next(line for line in res2.stdout.splitlines() if line.startswith("RESTORE_JSON:"))
        actual = json.loads(marker_line[len("RESTORE_JSON:") :])
        self.assertTrue(actual["restored"])
        self.assertEqual(actual["study_uid"], expected["study_uid"])
        self.assertEqual(actual["document_id"], expected["document_id"])
        self.assertEqual(actual["series_uid"], expected["series_uid"])
        self.assertEqual(actual["lesion_layer_id"], expected["lesion_layer_id"])
        self.assertEqual(actual["mask_digest"], expected["mask_digest"])
        self.assertEqual(actual["vol_digest"], expected["vol_digest"])
        self.assertEqual(actual["cursor"], expected["target_cursor"])
        self.assertEqual(actual["layout"], 2)
        self.assertEqual(actual["before_undo_len"], 4)
        self.assertEqual(actual["after_undo_len"], 3)
        self.assertEqual(actual["after_undo_nonzero"], 2)
        self.assertEqual(actual["warnings"], [])

        # Process 3: Directly execute `[sys.executable, str(ROOT / "main.py"), "--no-restore"]`
        res3 = subprocess.run(
            [sys.executable, str(ROOT / "main.py"), "--no-restore"],
            cwd=str(ROOT),
            env=env2,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(res3.returncode, 0, f"Process 3 (python main.py --no-restore) failed for {case_id}:\nSTDOUT:\n{res3.stdout}\nSTDERR:\n{res3.stderr}")
        marker_line_3 = next(line for line in res3.stdout.splitlines() if line.startswith("RESTORE_JSON:"))
        actual_3 = json.loads(marker_line_3[len("RESTORE_JSON:") :])
        self.assertFalse(actual_3["restored"], "--no-restore on python main.py must skip recent session restore")


if __name__ == "__main__":
    unittest.main(verbosity=2)
