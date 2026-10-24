"""Real-MRI, offscreen Qt acceptance for source-bound manual editing.

Run with QT_QPA_PLATFORM=offscreen and the dicom_gui Python environment.
This uses recovered public VS-SEG T1 DICOM only; it never starts a model.
Missing local DICOM is an explicit unittest skip, not a passing check.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np
from PySide6.QtCore import QPointF, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

import main
from constants import AXIAL, CORONAL, MANUAL_TRACK_LABEL, SAGITTAL

CASES = ROOT / "Annotation_Projects" / "recovered_vestibular_schwannoma_cases"


def _volume_digest(volume):
    return hashlib.sha256(memoryview(np.ascontiguousarray(volume))).hexdigest()


class RealMRIQtWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        manifest_path = CASES / "manifest.json"
        if not manifest_path.is_file():
            raise unittest.SkipTest(f"SKIP: recovered MRI manifest missing: {manifest_path}")
        cases = json.loads(manifest_path.read_text(encoding="utf-8"))["cases"]
        cls.dicom_dirs = {case["patient_id"]: CASES / case["dicom_path"] for case in cases}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        settings_path = str(Path(self.tmp.name) / "settings.ini")
        settings_patch = patch("annotation_lab.QSettings",
                               side_effect=lambda *_: QSettings(settings_path, QSettings.IniFormat))
        settings_patch.start()
        self.addCleanup(settings_patch.stop)
        for name, answer in (("information", None), ("warning", None),
                             ("question", QMessageBox.No)):
            message_patch = patch.object(QMessageBox, name, return_value=answer)
            message_patch.start()
            self.addCleanup(message_patch.stop)

    def _open(self, case_id):
        viewer = main.MedicalViewer(project_dir=str(Path(self.tmp.name) / "project"),
                                    autosave=False)
        viewer._kickoff_ai = lambda: None
        viewer.resize(1280, 800)
        viewer.show()
        viewer.load_data(str(self.dicom_dirs[case_id]))
        QTest.qWait(100)
        self.assertIsNotNone(viewer.study_document, f"{case_id}: source must connect")
        self.assertIsNotNone(viewer.active_series_uid)
        self.assertIsNotNone(viewer._active_source.source_binding)
        self.assertIsNotNone(viewer._active_source.affine)
        viewer.spin_brush.setValue(0)
        viewer.btn_mpr.setChecked(True)
        viewer.combo_layout.setCurrentIndex(0)
        self.app.processEvents()
        self.addCleanup(lambda: (viewer.close(), self.app.processEvents()))
        return viewer

    def _layer(self, viewer, layer_id):
        index = viewer.cb_layers.findData(layer_id)
        self.assertGreaterEqual(index, 0, f"layer missing from UI: {layer_id}")
        viewer.cb_layers.setCurrentIndex(index)
        self.app.processEvents()
        self.assertEqual(viewer.study_document.series[viewer.active_series_uid].active_layer_id,
                         layer_id)

    def _click_voxel(self, viewer, voxel, plane, *, erase=False):
        button = viewer.tool_btns["btn_erase" if erase else "btn_brush"]
        self.assertTrue(button.isEnabled(), "selected brush tool must be enabled")
        button.click()
        viewer.current_3d_pos = list(voxel)
        viewer.views[1]["cb_plane"].setCurrentIndex(plane)
        viewer.update_display()
        self.app.processEvents()
        view = viewer.views[1]["view"]
        mapping = viewer.views[1].get("patient_plane")
        self.assertIsNotNone(mapping, "real MRI must have patient-plane mapping")
        x, y, _ = mapping.voxel_to_scene(voxel)
        point = view.mapFromScene(QPointF(x + .5, y + .5))
        self.assertTrue(view.viewport().rect().contains(point),
                        f"mapped voxel outside visible view: {voxel}, {plane}, {point}")
        before = viewer.study_document.revision
        QTest.mousePress(view.viewport(), Qt.LeftButton, Qt.NoModifier, point)
        QTest.mouseRelease(view.viewport(), Qt.LeftButton, Qt.NoModifier, point)
        self.app.processEvents()
        self.assertEqual(viewer.study_document.revision, before + 1,
                         f"press/release must commit one edit: {voxel}, {plane}")
        self.assertEqual(int(viewer.volume_mask[voxel]), 0 if erase else MANUAL_TRACK_LABEL)

    def _case(self, case_id):
        folder = self.dicom_dirs.get(case_id)
        if folder is None or not folder.is_dir() or not any(folder.glob("*.dcm")):
            self.skipTest(f"SKIP: recovered MRI DICOM missing: {case_id}: {folder}")
        viewer = self._open(case_id)
        sid = viewer.active_series_uid
        doc = viewer.study_document
        shape = viewer.volume_hu.shape
        center = tuple(size // 2 for size in shape)
        self.assertTrue(all(size > 30 for size in shape))
        self._layer(viewer, "working-manual")
        self.assertFalse(viewer.btn_mesh3d.isEnabled())
        opened = []
        viewer._show_mesh_dialog = lambda lid, verts, faces, stats: opened.append(
            (lid, len(verts), len(faces), stats))
        viewer.show_mesh3d()
        self.assertEqual(opened, [], "empty mask must return without a mesh dialog")

        # Each plane uses the real patient-plane map and a viewport press/release.
        for plane in (AXIAL, CORONAL, SAGITTAL):
            self._click_voxel(viewer, center, plane)
            self.assertEqual(np.count_nonzero(viewer.volume_mask), 1)
            self._click_voxel(viewer, center, plane, erase=True)
            self.assertFalse(viewer.volume_mask.any())

        # A real UI-painted 3-D cluster exercises empty -> mesh -> empty return.
        viewer.spin_brush.setValue(4)
        for z in range(center[0] - 3, center[0] + 3):
            self._click_voxel(viewer, (z, center[1], center[2]), AXIAL)
        self.assertTrue(viewer.btn_mesh3d.isEnabled())
        viewer.show_mesh3d()
        self.assertEqual(len(opened), 1)
        lid, nverts, nfaces, stats = opened[0]
        self.assertEqual(lid, MANUAL_TRACK_LABEL)
        self.assertGreater(nverts, 0)
        self.assertGreater(nfaces, 0)
        self.assertGreater(stats["volume_mm3"], 0)
        for _ in range(6):
            self.assertTrue(viewer.btn_undo.isEnabled())
            viewer.btn_undo.click()
            self.app.processEvents()
        self.assertFalse(viewer.volume_mask.any())
        self.assertFalse(viewer.btn_mesh3d.isEnabled())
        viewer.show_mesh3d()
        self.assertEqual(len(opened), 1, "empty return must not reopen 3-D")

        # A new lesion layer is selected through the UI. 21 distinct single
        # voxel strokes span three source slices, three planes and two layers.
        viewer.spin_brush.setValue(0)
        self.assertTrue(viewer.btn_new_lesion.isEnabled())
        viewer.btn_new_lesion.click()
        lesion_id = doc.series[sid].active_layer_id
        self.assertNotEqual(lesion_id, "working-manual")
        strokes = []
        for i in range(21):
            layer_id = "working-manual" if i % 2 == 0 else lesion_id
            self._layer(viewer, layer_id)
            voxel = (center[0] - 2 + i % 5,
                     center[1] - 2 + i // 5,
                     center[2] - 3 + i % 7)
            self._click_voxel(viewer, voxel, (AXIAL, CORONAL, SAGITTAL)[i % 3])
            strokes.append((layer_id, voxel))
        self.assertGreaterEqual(len({voxel[0] for _, voxel in strokes}), 3)
        self.assertEqual(len(doc.history), 20, "only recent 20 Undo commands survive")
        self.assertEqual({command.view_plane for command in doc.history.commands},
                         {AXIAL, CORONAL, SAGITTAL})

        before_masks = {key: layer.mask.copy() for key, layer in doc.series[sid].layers.items()}
        before_source = deepcopy(doc.series[sid].source_binding)
        before_geometry = deepcopy(doc.series[sid].geometry_binding)
        before_volume = _volume_digest(doc.series[sid].source.volume)
        before_history = deepcopy(doc.history.commands)
        before_active = doc.series[sid].active_layer_id
        self.assertTrue(viewer.save_project(), f"{case_id}: disk save")
        project_path = Path(doc.project_path)
        self.assertTrue(project_path.is_file())
        viewer.close()
        self.app.processEvents()

        reopened = self._open(case_id)
        restored = reopened.study_document
        self.assertEqual(reopened.active_series_uid, sid)
        self.assertEqual(restored.series[sid].source_binding, before_source)
        self.assertEqual(restored.series[sid].geometry_binding, before_geometry)
        self.assertEqual(_volume_digest(restored.series[sid].source.volume), before_volume)
        self.assertEqual(restored.series[sid].active_layer_id, before_active)
        self.assertEqual(set(restored.series[sid].layers), set(before_masks))
        for layer_id, expected in before_masks.items():
            np.testing.assert_array_equal(restored.series[sid].layers[layer_id].mask, expected)
        self.assertEqual(restored.history.commands, before_history,
                         "all 20 command payloads must survive disk roundtrip")

        # Undo in the reopened UI, across both layers and views. The oldest
        # first stroke remains because the stack is capped at the last 20.
        for _ in range(20):
            self.assertTrue(reopened.btn_undo.isEnabled())
            reopened.btn_undo.click()
            self.app.processEvents()
        self.assertEqual(len(restored.history), 0)
        self.assertFalse(reopened.btn_undo.isEnabled())
        first_layer, first_voxel = strokes[0]
        for layer_id in ("working-manual", lesion_id):
            mask = restored.series[sid].layers[layer_id].mask
            self.assertEqual(np.count_nonzero(mask), 1 if layer_id == first_layer else 0)
            if layer_id == first_layer:
                self.assertEqual(int(mask[first_voxel]), MANUAL_TRACK_LABEL)

    def test_vs_seg_002(self):
        self._case("VS-SEG-002")

    def test_vs_seg_003(self):
        self._case("VS-SEG-003")


if __name__ == "__main__":
    unittest.main(verbosity=2)
