"""User-facing object, fat export and reconstruction regressions using generated CT."""

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import SimpleITK as sitk
from pydicom.uid import generate_uid
from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialogButtonBox,
    QLabel,
    QMessageBox,
    QPushButton,
    QSlider,
)
from test_gui import _write_min_dcm

import recon
from main import MedicalViewer
from project_store import capture_project_snapshot, load_project_snapshot, save_project_snapshot
from workstation_ui.object_masks import export_object, fat_mask, propagate_seed


class ObjectWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        dcm = self.root / "ct"
        dcm.mkdir()
        series, study = generate_uid(), generate_uid()
        yy, xx = np.ogrid[:64, :64]
        for z in range(9):
            plane = np.full((64, 64), -1000, np.int16)
            for x in (16, 48):
                plane[(yy - 31) ** 2 + (xx - x) ** 2 <= 12**2] = 40
                radius = max(0, 7 - abs(z - 4) * 2)
                if radius > 0:
                    plane[(yy - 31) ** 2 + (xx - x) ** 2 <= radius**2] = -110
            plane[59:62, :] = -110  # detached table
            _write_min_dcm(
                str(dcm / f"{z}.dcm"),
                plane.shape,
                series,
                z * 2.0,
                z + 1,
                pixels=plane,
                intercept=0,
                rescale_type="HU",
                pixel_spacing=(1.5, 1),
                study_uid=study,
            )
        self.v = MedicalViewer(autosave=False)
        self.v.persistence_dir = str(self.root / "cache")
        self.v._kickoff_ai = lambda: None
        self.v.load_data(str(dcm))
        self.v.show()
        self.app.processEvents()
        self.source = self.v._active_source
        self.addCleanup(self.v.close)

    def test_named_objects_and_export_roundtrip(self):
        v = self.v
        doc, rec, _ = v._object_context()
        for name, x in [("Left", 16), ("Right", 48)]:
            v.btn_new_lesion.click()
            layer = rec.layers[rec.active_layer_id]
            layer.display_name = name
            ids = [np.ravel_multi_index((z, 31, x), self.source.volume.shape) for z in (3, 4)]
            doc.edit_mask(self.source.series_uid, ids, 255)
        left, right = list(rec.layers.values())[-2:]
        self.assertNotEqual(left.color_hex, right.color_hex)
        path = self.root / "two.miwproj"
        save_project_snapshot(capture_project_snapshot(doc), path)
        reopened = load_project_snapshot(path)
        restored = reopened.series[self.source.series_uid].layers[left.layer_id]
        self.assertEqual((restored.display_name, restored.color_hex), ("Left", left.color_hex))
        v.clinical_sections.setCurrentIndex(0)
        QTest.keyClick(v.views[1]["view"].viewport(), Qt.Key_S)
        self.app.processEvents()
        self.assertTrue(v.btn_pick_object.isChecked())
        vd = v.views[1]
        v.slider_slice.setValue(4)
        self.app.processEvents()
        view = vd["view"]
        pixel = view.mapFromScene(16.5, 31.5)
        QTest.mouseClick(view.viewport(), Qt.LeftButton, pos=pixel)
        self.assertEqual(rec.active_layer_id, left.layer_id)
        with patch(
            "workstation_ui.object_tools.QFileDialog.getExistingDirectory",
            return_value=str(self.root),
        ):
            v.btn_export_object.click()
        (output,) = self.root.glob("Left-*")
        loaded = sitk.ReadImage(str(output / "mask.nrrd"))
        np.testing.assert_array_equal(sitk.GetArrayFromImage(loaded), left.mask)
        np.testing.assert_allclose(
            loaded.TransformIndexToPhysicalPoint((16, 31, 4)),
            (self.source.affine @ (16, 31, 4, 1))[:3],
        )
        self.assertEqual(len(list((output / "slices").glob("*.png"))), 9)
        self.assertFalse(sitk.GetArrayFromImage(loaded)[:, 31, 48].any())

    def test_body_regions_padding_and_exports(self):
        source = self.source
        mask = fat_mask(source)
        self.assertEqual(mask[4, 31, 16], 1)
        self.assertEqual(mask[4, 31, 48], 1)
        self.assertFalse(mask[:, 59:].any())
        source.datasets[4].PixelPaddingValue = -109
        source.datasets[4].PixelPaddingRangeLimit = -111
        self.assertFalse(fat_mask(source)[4].any())
        directory = export_object(
            self.root, source, mask, "fat", details={"lower_hu": -190, "upper_hu": -30}
        )
        with (directory / "measurements.csv").open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[-1]["slice_1_based"], "TOTAL")
        self.assertAlmostEqual(float(rows[-1]["volume_ml"]), mask.sum() * 3 / 1000)
        self.assertEqual(
            json.loads((directory / "manifest.json").read_text())["shape_zyx"], [9, 64, 64]
        )
        self.assertNotEqual(directory, export_object(self.root, source, mask, "fat", details={}))

    def test_manual_object_export_excludes_padding_from_hu_statistics(self):
        source = self.source
        # Three valid samples on slice 4, only padding on slice 5, one valid on slice 6.
        source.datasets[4].PixelPaddingValue = -109
        source.datasets[4].PixelPaddingRangeLimit = -111
        mask = np.zeros(source.volume.shape, dtype=np.uint8)
        mask[3, 31, [16, 17, 26]] = 1
        mask[4, 31, 16] = 1
        mask[5, 31, 26] = 1
        dest = export_object(self.root, source, mask, "object", details={})
        with (dest / "measurements.csv").open(encoding="utf-8-sig") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(rows[4]["valid_hu_voxels"], "0")
        self.assertEqual(rows[4]["mean_hu"], "")
        self.assertEqual(rows[4]["voxels"], "1")
        self.assertEqual(rows[-1]["voxels"], "5")
        self.assertEqual(rows[-1]["valid_hu_voxels"], "4")
        self.assertAlmostEqual(float(rows[-1]["mean_hu"]), -35)
        metadata = json.loads((dest / "manifest.json").read_text())
        self.assertEqual(metadata["dicom_pixel_padding"]["by_slice"][4], [-109, -111])
        self.assertEqual(metadata["dicom_pixel_padding"]["by_slice"][3], [None, None])

    def test_cancel_fat_measurement_does_not_show_incomplete_result(self):
        from PySide6.QtWidgets import QProgressDialog

        progress = []
        original = QProgressDialog.setValue

        def cancel_after_two(dialog, value):
            original(dialog, value)
            progress.append(value)
            if value == 2:
                dialog.cancel()

        with patch.object(QProgressDialog, "setValue", cancel_after_two), patch.object(
            self.v, "_preview_volume"
        ) as preview:
            self.v.btn_fat.click()
        self.assertEqual(progress, [0, 1, 2])
        preview.assert_not_called()

    def test_propagation_preview_cancel_apply_and_undo(self):
        v = self.v
        v.btn_new_lesion.click()
        doc, rec, layer = v._object_context()
        source, sid = self.source, self.source.series_uid
        v.slider_slice.setValue(4)
        pattern = source.volume[4] == -110
        pattern[:, 32:] = False
        pattern[59:] = False
        ids = np.flatnonzero(pattern) + 4 * 64 * 64
        doc.edit_mask(sid, ids, 255)
        v._sync_committed_edit()
        old = layer.mask.copy()
        with patch.object(v, "_preview_volume", return_value=False):
            v.btn_propagate.click()
        np.testing.assert_array_equal(layer.mask, old)
        with patch.object(v, "_preview_volume", return_value=True) as review:
            v.btn_propagate.click()
            self.assertTrue(review.called)
        self.assertTrue(layer.mask[2].any())
        self.assertLess(layer.mask[2].sum(), layer.mask[4].sum())
        self.assertFalse(layer.mask[:, :, 32:].any())
        np.testing.assert_array_equal(layer.mask[4], old[4])
        self.assertFalse(layer.mask[0].any())
        v.btn_undo.click()
        np.testing.assert_array_equal(layer.mask, old)
        with patch.object(
            v, "_preview_volume", side_effect=lambda *a, **k: (v.btn_new_lesion.click(), True)[1]
        ):
            v._propagate_object()
        np.testing.assert_array_equal(layer.mask, old)
        self.assertNotEqual(rec.active_layer_id, layer.layer_id)
        with self.assertRaises(ValueError):
            propagate_seed(source.volume, np.zeros_like(old), 4)

    def test_object_identity_copy_cancel_roundtrip_and_stale_picker(self):
        v = self.v
        sid = self.source.series_uid
        doc, rec, _ = v._object_context()
        v.btn_new_lesion.click()
        left = rec.layers[rec.active_layer_id]
        left.display_name = "Left"
        doc.edit_mask(sid, [24], 255)
        path = self.root / "left.npz"
        self.assertTrue(v.export_working_mask(str(path)))
        v.btn_new_lesion.click()
        right = rec.layers[rec.active_layer_id]
        right.display_name = "Right"
        doc.edit_mask(sid, [36], 255)
        original = right.mask.copy()
        rev = doc.revision
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No) as ask:
            self.assertFalse(v.import_working_mask(str(path)))
            self.assertEqual(ask.call_args.args[-1], QMessageBox.No)
            self.assertIn("Left", ask.call_args.args[2])
            self.assertIn("Right", ask.call_args.args[2])
        self.assertEqual(rev, doc.revision)
        np.testing.assert_array_equal(original, right.mask)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.assertTrue(v.import_working_mask(str(path)))
        np.testing.assert_array_equal(left.mask, right.mask)
        v._undo_mask_edit()
        np.testing.assert_array_equal(original, right.mask)

        def change_layer(*args):
            v.cb_layers.setCurrentIndex(v.cb_layers.findData(left.layer_id))
            return str(path), ""

        with patch("annotation_lab.QFileDialog.getOpenFileName", side_effect=change_layer):
            self.assertFalse(v.import_working_mask())
        np.testing.assert_array_equal(original, right.mask)
        self.assertTrue(v.import_working_mask(str(path)))

    def test_seed_offset_multi_anchor_and_confidence_undo(self):
        v = self.v
        v.btn_new_lesion.click()
        doc, rec, layer = v._object_context()
        source, sid = self.source, self.source.series_uid
        yy, xx = np.ogrid[:64, :64]
        disk = (yy - 31)**2 + (xx - 16)**2 <= 5**2
        volume = np.full(source.volume.shape, -45.)
        volume[:, disk] = (np.arange(9) - 4)[:, None] * 0.4
        seed = np.zeros(volume.shape, np.uint8)
        seed[4, disk] = 255
        result = propagate_seed(volume, seed, 4)
        self.assertTrue(np.all(result[:, disk] == 255))
        np.testing.assert_array_equal(result, propagate_seed(volume + 100, seed, 4))
        np.testing.assert_array_equal(propagate_seed(np.zeros_like(volume), seed, 4), seed)
        initial = seed * 0
        for z in (3, 5):
            initial[z] = (source.volume[z] == -110) & (xx < 32) & (yy < 58)
        confidence = np.full_like(seed, 247)
        doc.replace_mask(sid, initial, confidence, layer_id=layer.layer_id)
        v._sync_committed_edit()
        with patch("workstation_ui.object_tools.QInputDialog.getItem", return_value=("6", True)) as pick, \
                patch.object(v, "_preview_volume", return_value=True) as preview:
            v.btn_propagate.click()
        self.assertEqual(pick.call_args.args[3], ["4", "6"])
        np.testing.assert_array_equal(preview.call_args.kwargs["existing_slices"], initial.any(axis=(1, 2)))
        self.assertEqual(preview.call_args.args[2], 5)
        changed = layer.mask != initial
        self.assertTrue(changed[4].any() and changed[6].any())
        self.assertFalse(changed[:4].any())
        self.assertTrue((layer.confidence[changed] == 0).all())
        self.assertTrue((layer.confidence[~changed] == 247).all())
        v.btn_undo.click()
        np.testing.assert_array_equal(initial, layer.mask)
        np.testing.assert_array_equal(confidence, layer.confidence)
        with patch("workstation_ui.object_tools.QInputDialog.getItem", return_value=("", False)), \
                patch.object(v, "_preview_volume") as preview:
            v.btn_propagate.click()
            preview.assert_not_called()

    def test_propagation_dialog_distinguishes_preserved_and_new_slices(self):
        v = self.v
        seed = np.zeros_like(self.source.volume, dtype=np.uint8)
        seed[4, 28:34, 14:19] = 255
        result = seed.copy()
        result[3] = seed[4]
        colors = []

        def review():
            dialog = self.app.activeModalWidget()
            label = next(item for item in dialog.findChildren(QLabel) if not item.pixmap().isNull())
            slider = dialog.findChild(QSlider)
            for index in (4, 3):
                slider.setValue(index)
                img = label.pixmap().toImage()
                color = img.pixelColor(round(img.width() * 16.5/64), round(img.height() * 31.5/64))
                colors.append((color.red(), color.blue()))
            dialog.reject()

        QTimer.singleShot(0, review)
        self.assertFalse(v._preview_volume(self.source, result, 4, "Review", "Slices 4, 5",
                                           accept=True, existing_slices=seed.any(axis=(1, 2))))
        self.assertGreater(colors[0][1], colors[0][0])
        self.assertGreater(colors[1][0], colors[1][1])

    def test_outline_shortcut_visibility_and_coronal_legend(self):
        v = self.v
        v.btn_new_lesion.click()
        doc, rec, layer = v._object_context()
        layer.display_name = "Left"
        layer.mask[3, 31, 16] = 255
        v._sync_committed_edit()
        vd = v.views[1]
        view = vd["view"]
        target = view.viewport()
        v.btn_outline_object.click()
        QTest.keyClick(target, Qt.Key_S)
        self.assertTrue(v.btn_pick_object.isChecked())
        QTest.keyClick(target, Qt.Key_Escape)
        self.assertFalse(v.btn_pick_object.isChecked())
        self.assertTrue(v.btn_outline_object.isChecked())
        v.slider_slice.setValue(3)
        QTest.keyClick(target, Qt.Key_S)
        QTest.mouseClick(target, Qt.LeftButton, pos=view.mapFromScene(16.5, 31.5))
        self.assertFalse(v.btn_pick_object.isChecked())
        self.assertTrue(v.btn_outline_object.isChecked())
        before = doc.revision
        QTest.mousePress(target, Qt.LeftButton, pos=view.mapFromScene(12.5, 27.5))
        QTest.mouseMove(target, view.mapFromScene(22.5, 27.5))
        vd["chk_anno"].setChecked(False)
        self.assertFalse(view.is_drawing)
        vd["chk_anno"].setChecked(True)
        QTest.mouseRelease(target, Qt.LeftButton, pos=view.mapFromScene(17.5, 37.5))
        self.assertEqual(doc.revision, before)
        v.current_3d_pos = [1, 31, 16]
        vd["cb_plane"].setCurrentIndex(1)
        v.update_display()
        self.assertIn("Left", v.lbl_ai_legend.text())
        vd["chk_anno"].setChecked(False)
        self.assertNotIn("Left", v.lbl_ai_legend.text())

    def test_overlapping_names_cancel_restores_outline(self):
        v = self.v
        doc, rec, _ = v._object_context()
        layers = []
        for _ in range(2):
            v.btn_new_lesion.click()
            layer = rec.layers[rec.active_layer_id]
            layer.display_name = "Eye"
            doc.edit_mask(self.source.series_uid, [np.ravel_multi_index((4, 31, 16), layer.mask.shape)], 255)
            layers.append(layer)
        v._sync_committed_edit()
        v.slider_slice.setValue(4)
        v.btn_outline_object.click()
        view = v.views[1]["view"]
        target = view.viewport()
        QTest.keyClick(target, Qt.Key_S)
        with patch("workstation_ui.object_tools.QInputDialog.getItem", return_value=("", False)) as pick:
            QTest.mouseClick(target, Qt.LeftButton, pos=view.mapFromScene(16.5, 31.5))
        for choice, layer in zip(pick.call_args.args[3], layers, strict=True):
            self.assertIn(layer.color_hex, choice)
            self.assertIn(layer.lesion_id[:8], choice)
        self.assertFalse(v.btn_pick_object.isChecked())
        self.assertTrue(v.btn_outline_object.isChecked())
        self.assertEqual(rec.active_layer_id, layers[-1].layer_id)

    def test_export_cancel_stale_failure_and_retry(self):
        v = self.v
        v.btn_new_lesion.click()
        doc, rec, layer = v._object_context()
        layer.display_name = "Retry"
        doc.edit_mask(self.source.series_uid, [19], 255)
        using = "workstation_ui.object_tools.QFileDialog.getExistingDirectory"
        with patch(using, return_value=""):
            v.btn_export_object.click()
        self.assertFalse(list(self.root.glob("Retry-*")))
        with patch(using, return_value=str(self.root)), \
                patch("workstation_ui.object_masks.QImage.save", return_value=False):
            v.btn_export_object.click()
        self.assertFalse(list(self.root.glob("Retry-*")))
        with patch(using, return_value=str(self.root)):
            v.btn_export_object.click()
            v.btn_export_object.click()
        exports = list(self.root.glob("Retry-*"))
        self.assertEqual(len(exports), 2)
        for export in exports:
            self.assertTrue((export / "manifest.json").is_file())

        def changed(*args):
            v.btn_new_lesion.click()
            return str(self.root)

        with patch(using, side_effect=changed):
            v.btn_export_object.click()
        self.assertEqual(set(self.root.glob("Retry-*")), set(exports))

    def test_resume_folder_creation_reopen_and_legacy_patient_gate(self):
        v = self.v
        doc, rec, previous = v._object_context()
        source, sid = self.source, self.source.series_uid
        mask = np.zeros_like(previous.mask)
        mask[4, 31, 16:19] = [1, 255, 1]
        identity = "f" * 32
        lid = "lesion-" + identity
        new = export_object(self.root, source, mask, "左眼",
                            details={"layer_id": lid, "lesion_id": identity, "color": "#ac7321"})
        chooser = "workstation_ui.object_tools.QFileDialog.getExistingDirectory"
        with patch(chooser, return_value=str(new)):
            v.btn_import_object.click()
        self.assertEqual(rec.active_layer_id, lid)
        np.testing.assert_array_equal(rec.layers[lid].mask, mask)
        self.assertEqual((rec.layers[lid].display_name, rec.layers[lid].color_hex), ("左眼", "#ac7321"))
        unchanged = doc.revision, len(doc.history), rec.layers[lid].provenance.copy()
        rec.layers[lid].confidence = np.full_like(mask, 201)
        with patch(chooser, return_value=str(new)), patch.object(v, '_stop_ai_for_manual_edit') as stop:
            self.assertTrue(v._import_object_bundle())
            stop.assert_not_called()
        self.assertEqual(unchanged, (doc.revision, len(doc.history), rec.layers[lid].provenance))
        self.assertTrue((rec.layers[lid].confidence == 201).all())
        rec.layers[lid].confidence = None
        project = self.root / "restored.miwproj"
        save_project_snapshot(capture_project_snapshot(doc), project)
        reopened = load_project_snapshot(project)
        reopened.attach_sources([source])
        restored = reopened.undo()
        self.assertNotIn(lid, reopened.series[sid].layers)
        reopened.history.commit(reopened, restored)
        np.testing.assert_array_equal(reopened.series[sid].layers[lid].mask, mask)

        manifest = new / "manifest.json"
        meta = json.loads(manifest.read_text())
        for key in ("bundle_schema", "patient_binding_sha256", "mask_sha256"):
            del meta[key]
        manifest.write_text(json.dumps(meta))
        doc.edit_mask(sid, [5], 255)
        with patch(chooser, return_value=str(new)), patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.assertTrue(v._import_object_bundle())
        np.testing.assert_array_equal(rec.layers[lid].mask, mask)
        for ds in source.datasets:
            ds.PatientID = "DIFFERENT"
        revision = doc.revision
        with patch(chooser, return_value=str(new)):
            self.assertFalse(v._import_object_bundle())
        self.assertEqual(doc.revision, revision)
        for ds in source.datasets:
            ds.PatientID = ""
            ds.IssuerOfPatientID = "RESEARCH"
        rec.patient_id, rec.patient_issuer = "", "RESEARCH"
        with patch(chooser, return_value=str(new)):
            self.assertTrue(v._import_object_bundle())
            rec.patient_id = None
            self.assertFalse(v._import_object_bundle())
            rec.patient_id, rec.patient_issuer = "", "OTHER"
            self.assertFalse(v._import_object_bundle())
            rec.patient_issuer = None
            self.assertFalse(v._import_object_bundle())
        self.assertEqual(doc.revision, revision)
        v.btn_undo.click()
        self.assertEqual(rec.layers[lid].mask.flat[5], 255)
        v.btn_undo.click()
        v.btn_undo.click()
        self.assertNotIn(lid, rec.layers)
        self.assertEqual(rec.active_layer_id, previous.layer_id)
        with patch(chooser, return_value=str(new)):
            self.assertFalse(v._import_object_bundle())
        self.assertNotIn(lid, rec.layers)

    def test_preview_adjustable_interval_and_per_slice_exclusion(self):
        v = self.v
        v.btn_new_lesion.click()
        doc, rec, layer = v._object_context()
        sid = self.source.series_uid
        disk = (self.source.volume[4] == -110)
        disk[:, 32:] = False
        disk[59:] = False
        doc.edit_mask(sid, np.flatnonzero(disk) + 4 * disk.size, 255)
        v._sync_committed_edit()
        before = layer.mask.copy()
        observed = []

        def inspect():
            d = self.app.activeModalWidget()
            slider, check = d.findChild(QSlider), d.findChild(QCheckBox)
            buttons = d.findChild(QDialogButtonBox)
            start, end, _ = [b for b in d.findChildren(QPushButton) if b.parent() is d][:3]
            slider.setValue(2)
            end.click()
            slider.setValue(6)
            observed.append(check.isChecked())
            end.click()
            observed.append(check.isChecked())
            start.click()
            check.click()
            observed.append(buttons.button(QDialogButtonBox.Ok).isEnabled())
            observed.append(any("0.0 mm²" in label.text() for label in d.findChildren(QLabel)))
            check.click()
            buttons.button(QDialogButtonBox.Ok).click()

        QTimer.singleShot(0, inspect)
        v.btn_propagate.click()
        self.assertEqual(observed, [False, True, False, True])
        self.assertEqual(np.flatnonzero(layer.mask.any(axis=(1, 2))).tolist(), [4, 6])
        v.btn_undo.click()
        np.testing.assert_array_equal(layer.mask, before)

    def test_motion_guard_and_exposed_pad_keep_normal_fat(self):
        from dataclasses import replace

        yy, xx = np.ogrid[:80, :90]
        v = np.full((9, 80, 90), -45., np.float32)
        seed = np.zeros(v.shape, np.uint8)
        seed[1] = (yy - 38)**2 + (xx - 30)**2 <= 6**2
        for z, plane in enumerate(v):
            plane[(yy - 38)**2 + (xx - (30 if z < 5 else 32))**2 <= 36] = 0
        result = propagate_seed(v, seed, 1, affine=np.diag([1., 1., 2., 1.]))
        self.assertFalse(result[5:].any())
        for z, plane in enumerate(v):
            plane.fill(-45)
            plane[(yy - 38)**2 + (xx - (29 + z))**2 <= 36] = 0
        self.assertTrue(np.all(propagate_seed(v, seed, 1).astype(bool) == (v == 0)))

        tissue = ((yy - 33) / 19)**2 + ((xx - 44) / 25)**2 <= 1
        ring = tissue & (((yy - 33) / 16)**2 + ((xx - 44) / 22)**2 >= 1)
        core = (yy - 33)**2 + (xx - 44)**2 <= 4**2
        plane = np.full((80, 90), -1000, np.float32)
        plane[tissue] = 40
        plane[ring | core] = -110
        plane[52:60, 42:48] = 40
        plane[60:65, 18:71] = -110
        source = replace(self.source, volume=np.repeat(plane[None], 9, axis=0))
        out = fat_mask(source)
        self.assertFalse(out[:, 60:65, 18:71].any())
        self.assertTrue(out[:, (ring | core) & (plane == -110)].all())

    def test_fat_review_corrects_export_and_maps_last_pixel(self):
        from workstation_ui.object_tools import FatReviewImage

        v = self.v
        v.slider_slice.setValue(4)
        original = fat_mask(self.source)
        results = []

        def click_preview():
            dialog = self.app.activeModalWidget()
            label = dialog.findChild(FatReviewImage)
            box = label.image_rectangle()
            def point(x, y):
                return QPoint(box.left() + int(x * box.width() / 64), box.top() + int(y * box.height() / 64))
            combo = dialog.findChild(QComboBox)
            combo.setCurrentIndex(1)
            for attempt in range(2):
                QTest.mousePress(label, Qt.LeftButton, pos=point(11, 26))
                QTest.mouseMove(label, point(22, 37))
                QTest.mouseRelease(label, Qt.LeftButton, pos=point(22, 37))
                if attempt == 0:
                    dialog.findChildren(QPushButton)[0].click()
            button = next(b for b in dialog.findChildren(QPushButton) if "导出" in b.text() or "Export" in b.text())
            button.click()
            dialog.reject()

        def saved(source, mask, name, details, valid):
            results.append((mask.copy(), list(details["review_edits"])))

        with patch.object(v, "_write_bundle", side_effect=saved):
            QTimer.singleShot(0, click_preview)
            v.btn_fat.click()
        mask, edits = results[0]
        self.assertFalse(mask[4, 31, 16])
        self.assertTrue(mask[4, 31, 48])
        np.testing.assert_array_equal(mask[:4], original[:4])
        self.assertEqual([e["action"] for e in edits], ["exclude"])
        label = FatReviewImage((512, 1024))
        from PySide6.QtGui import QPixmap
        label.setPixmap(QPixmap(400, 200))
        label.resize(400, 200)
        label.editing = True
        coords = []
        label.region_selected.connect(lambda *args: coords.append(args))
        QTest.mousePress(label, Qt.LeftButton, pos=QPoint(0, 1))
        QTest.mouseRelease(label, Qt.LeftButton, pos=QPoint(399, 199))
        self.assertEqual(coords[0][1::2], (512, 1024))

    def test_reconstruction_options_and_mode_undo(self):
        v = self.v
        v.btn_new_lesion.click()
        before = v.study_document.revision
        v.tabs.setCurrentWidget(v.tab_recon)
        QTest.keyClick(v, Qt.Key_Z, Qt.ControlModifier)
        self.assertEqual(v.study_document.revision, before)
        v.cb_phantom_kind.setCurrentIndex(2)
        v.btn_phantom.click()
        v.btn_gen_sino.click()
        self.assertTrue(v.btn_fbp.isEnabled())
        v.cb_fbp_interp.setCurrentIndex(1)
        v.btn_fbp.click()
        self.assertFalse(v.views[4]["view"].image_item.pixmap().isNull())
        v.rad_60.click()
        self.assertIsNone(v.current_sinogram)
        self.assertFalse(v.btn_fbp.isEnabled())
        v.cb_art_method.setCurrentText("SART")
        v.cb_art_iter.setCurrentText("1")
        v.btn_art.click()
        self.assertEqual(len(v.current_theta), 60)
        self.assertGreater(np.ptp(v._last_recon_img), 0)
        self.assertTrue(np.isfinite(v._last_recon_img).all())
        with self.assertRaises(ValueError):
            recon.compute_sart(np.full((16, 4), np.nan), np.arange(4), 1)
